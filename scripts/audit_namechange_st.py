#!/usr/bin/env python3
"""Audit historical ST-name candidates against immutable execution facts.

Name-effective and announcement dates are source claims. Responses fetched
after the represented sessions do not prove their historical provider vintage.
The output is therefore diagnostic even when its source-year coverage is exact.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from uq.backtest.execution_facts import ExecutionFactsStore
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


FIELDS = "ts_code,name,start_date,end_date,ann_date,change_reason"
_COLUMNS = FIELDS.split(",")
_SUFFIXES = {"SH": "XSHG", "SZ": "XSHE", "BJ": "XBSE"}


def _source_date(value: Any, *, label: str, nullable: bool = False) -> str | None:
    if nullable and (value is None or pd.isna(value)):
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value):
        raise ContractError(f"namechange {label} must be a YYYYMMDD date")
    try:
        if date.fromisoformat(value).strftime("%Y%m%d") != value:
            raise ValueError
    except ValueError as exc:
        raise ContractError(f"namechange {label} is not a calendar date") from exc
    return value


def _source_rows(frame: pd.DataFrame, lower: str, upper: str) -> pd.DataFrame:
    if frame.columns.tolist() != _COLUMNS:
        raise ContractError("namechange response columns differ from the bound request")
    rows: list[dict[str, Any]] = []
    for row in frame.itertuples(index=False, name=None):
        code, name, start_raw, end_raw, ann_raw, reason = row
        match = re.fullmatch(r"([0-9]{6})\.(SH|SZ|BJ)", str(code))
        if not isinstance(name, str) or not name.strip():
            raise ContractError("namechange response has an invalid name")
        start = _source_date(start_raw, label="start_date")
        end = _source_date(end_raw, label="end_date", nullable=True)
        ann = _source_date(ann_raw, label="ann_date")
        if not lower <= ann <= upper:
            raise ContractError("namechange response announcement is outside its bound query")
        if end is not None and end < start:
            raise ContractError("namechange response ends before it starts")
        if reason is not None and not isinstance(reason, str) and not pd.isna(reason):
            raise ContractError("namechange response has invalid change_reason")
        rows.append({
            "instrument": f"{match[1]}.{_SUFFIXES[match[2]]}" if match else None,
            "name": name.strip(), "start_date": start, "end_date": end,
            "ann_date": ann,
        })
    result = pd.DataFrame(rows, columns=["instrument", "name", "start_date", "end_date", "ann_date"])
    if result.duplicated().any():
        raise ContractError("namechange response contains duplicate history rows")
    return result


def _expected_queries(start: date, end: date) -> list[dict[str, str]]:
    return [{
        "start_date": max(start, date(year, 1, 1)).strftime("%Y%m%d"),
        "end_date": min(end, date(year, 12, 31)).strftime("%Y%m%d"),
        "fields": FIELDS,
    } for year in range(start.year, end.year + 1)]


def audit(
    facts_root: Path, facts_generation: str, snapshot_root: Path, fetch_report: Path,
    *, announcement_start: date, announcement_end: date,
) -> dict[str, Any]:
    if announcement_end < announcement_start:
        raise ContractError("namechange audit announcement end precedes start")
    fact_manifest, facts = ExecutionFactsStore(facts_root).read(facts_generation)
    # The owning read verifies every fact byte; retain only audit columns so
    # the full-market window does not keep the wide execution panel in memory.
    facts = facts[["date", "instrument", "is_st"]].copy()
    report_bytes = fetch_report.read_bytes()
    try:
        fetch = json.loads(report_bytes)
    except ValueError as exc:
        raise ContractError("namechange fetch report is malformed") from exc
    expected = _expected_queries(announcement_start, announcement_end)
    if (not isinstance(fetch, dict) or fetch.get("endpoint") != "namechange"
            or fetch.get("status") not in {"published", "already_present"}
            or not isinstance(fetch.get("results"), list)
            or len(fetch["results"]) != len(expected)
            or fetch.get("query_count") != len(expected)):
        raise ContractError("namechange audit requires a completed annual fetch report")

    store = TushareDependencyStore(snapshot_root)
    source_frames: list[pd.DataFrame] = []
    bindings: list[dict[str, str]] = []
    total_source_rows = 0
    for row, query in zip(fetch["results"], expected, strict=True):
        if (not isinstance(row, dict) or row.get("query") != query
                or row.get("status") not in {"published", "already_present"}
                or not isinstance(row.get("generation_id"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", row["generation_id"])):
            raise ContractError("namechange fetch report has a missing or changed annual query")
        manifest, frame = store.read_frame(row["generation_id"], dataset="namechange")
        if manifest["query"] != query or manifest["row_count"] != row.get("row_count"):
            raise ContractError("namechange snapshot disagrees with the fetch report")
        source_frames.append(_source_rows(frame, query["start_date"], query["end_date"]))
        total_source_rows += len(frame)
        bindings.append({
            "announcement_year": query["start_date"][:4],
            "generation_id": row["generation_id"],
            "data_checksum_sha256": manifest["data_artifact"]["checksum_sha256"],
        })
    if total_source_rows != fetch.get("row_count"):
        raise ContractError("namechange fetch report row count disagrees with source snapshots")
    names = pd.concat(source_frames, ignore_index=True)
    if names.duplicated().any():
        raise ContractError("namechange annual snapshots repeat a history row")
    unmappable_source_rows = int(names["instrument"].isna().sum())
    names = names.loc[names["instrument"].notna()].copy()

    totals = {
        "fact_rows": len(facts),
        "name_history_covered_fact_rows": 0,
        "name_history_missing_fact_rows": 0,
        "name_history_ambiguous_fact_rows": 0,
        "source_announcement_after_session_rows": 0,
        "source_announcement_on_session_rows": 0,
        "candidate_st_prior_announcement_rows": 0,
        "candidate_st_same_day_announcement_rows": 0,
        "candidate_st_disagrees_with_fact_rows": 0,
    }
    daily: list[dict[str, Any]] = []
    for day, group in facts.groupby("date", sort=True):
        compact = day.replace("-", "")
        active = names.loc[
            names["start_date"].le(compact)
            & (names["end_date"].isna() | names["end_date"].ge(compact))
        ]
        ambiguous = set(active.loc[active.duplicated("instrument", keep=False), "instrument"])
        unique = active.loc[~active["instrument"].isin(ambiguous)]
        joined = group[["instrument", "is_st"]].merge(
            unique[["instrument", "name", "ann_date"]], on="instrument", how="left",
            validate="one_to_one",
        )
        has_name = joined["name"].notna()
        is_ambiguous = joined["instrument"].isin(ambiguous)
        is_st_name = joined["name"].fillna("").str.upper().str.startswith(("ST", "*ST"))
        announced_prior = joined["ann_date"].lt(compact).fillna(False)
        announced_today = joined["ann_date"].eq(compact).fillna(False)
        announced_later = joined["ann_date"].gt(compact).fillna(False)
        prior_st = is_st_name & announced_prior
        counts = {
            "date": day,
            "fact_rows": len(group),
            "name_history_covered_fact_rows": int(has_name.sum()),
            "name_history_missing_fact_rows": int((~has_name & ~is_ambiguous).sum()),
            "name_history_ambiguous_fact_rows": int(is_ambiguous.sum()),
            "source_announcement_after_session_rows": int(announced_later.sum()),
            "source_announcement_on_session_rows": int(announced_today.sum()),
            "candidate_st_prior_announcement_rows": int(prior_st.sum()),
            "candidate_st_same_day_announcement_rows": int((is_st_name & announced_today).sum()),
            "candidate_st_disagrees_with_fact_rows": int((prior_st & ~joined["is_st"]).sum()),
        }
        daily.append(counts)
        for key in totals:
            if key != "fact_rows":
                totals[key] += counts[key]
    return {
        "record_version": 1,
        "kind": "namechange_st_candidate_audit",
        "status": "diagnostic_only",
        "historical_vintage_verified": False,
        "announcement_start": announcement_start.isoformat(),
        "announcement_end": announcement_end.isoformat(),
        "facts_generation_id": facts_generation,
        "facts_manifest_digest_sha256": fact_manifest["manifest_digest_sha256"],
        "fetch_report_sha256": hashlib.sha256(report_bytes).hexdigest(),
        "source_bindings": bindings,
        "source_rows": total_source_rows,
        "source_unmappable_code_rows": unmappable_source_rows,
        "totals": totals,
        "daily": daily,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facts-root", type=Path, required=True)
    parser.add_argument("--facts-generation", required=True)
    parser.add_argument("--snapshot-root", type=Path, required=True)
    parser.add_argument("--fetch-report", type=Path, required=True)
    parser.add_argument("--announcement-start", type=date.fromisoformat, required=True)
    parser.add_argument("--announcement-end", type=date.fromisoformat, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    result = audit(
        args.facts_root, args.facts_generation, args.snapshot_root, args.fetch_report,
        announcement_start=args.announcement_start, announcement_end=args.announcement_end,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "status": result["status"], "out": str(args.out),
        "sessions": len(result["daily"]),
        "candidate_st_rows": result["totals"]["candidate_st_prior_announcement_rows"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
