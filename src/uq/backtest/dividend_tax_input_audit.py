"""Read-only source coverage audit for domestic-individual dividend tax inputs.

An owning read verifies the immutable disclosure bytes, but neither that read
nor a retrospective vendor value approves the issuer's taxable income. This
report deliberately cannot authorize a market event panel.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from ..contracts.dividend_events import DividendEventStore
from ..contracts.tushare_dependency import TushareDependencyStore
from ..errors import ContractError


def audit_dividend_tax_inputs(
    root: Path | str, *, announcement_start: date, announcement_end: date,
    ex_start: date, ex_end: date, source_snapshot_root: Path | str | None = None,
) -> dict[str, Any]:
    """Classify implemented ex-date keys from bounded announcement partitions.

    A same-key tie on the newest announcement date stays ambiguous. Fiscal
    periods absent from the latest partition also stay unresolved. Partition
    gaps remain unknown unless every absent event partition is backed by an
    owning read of an exact-query, empty raw response. Such retrospective
    coverage still says nothing about point-in-time source availability.
    """
    if announcement_end < announcement_start or ex_end < ex_start or announcement_end > ex_end:
        raise ContractError("dividend tax audit has invalid date bounds")
    store = DividendEventStore(root)
    partitions = [day for day in store.list_partitions() if announcement_start <= day <= announcement_end]
    if not partitions:
        raise ContractError("dividend tax audit has no announcement partitions")

    candidates: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    bindings: list[dict[str, Any]] = []
    fetched_at_by_announcement: dict[str, str] = {}
    implemented_rows = 0
    for announced in partitions:
        manifest = store.read_manifest(announced)
        frame = store.read_events(announced)
        if len(frame) != manifest["event_count"]:
            raise ContractError("dividend tax audit source row count mismatch")
        bindings.append({
            "announcement_date": announced.isoformat(),
            "generation_id": manifest["generation_id"],
            "events_sha256": manifest["events_artifact"]["checksum_sha256"],
            "source_fetched_at": manifest["source_fetched_at"],
        })
        fetched_at_by_announcement[announced.isoformat()] = manifest["source_fetched_at"]
        selected = frame.loc[
            frame["div_proc"].eq("实施")
            & frame["ex_date"].between(ex_start.isoformat(), ex_end.isoformat())
        ]
        implemented_rows += len(selected)
        for row in selected.to_dict(orient="records"):
            if row["ann_date"] != announced.isoformat():
                raise ContractError("dividend tax audit partition and row announcement disagree")
            candidates[(row["instrument"], row["ex_date"])].append(row)

    counts: Counter[str] = Counter()
    events: list[dict[str, Any]] = []
    for (instrument, ex_date), revisions in sorted(candidates.items()):
        latest_date = max(row["ann_date"] for row in revisions)
        fetched_at = fetched_at_by_announcement[latest_date]
        fetched_after_ex_date = datetime.fromisoformat(fetched_at).date() > date.fromisoformat(ex_date)
        if fetched_after_ex_date:
            counts["source_fetched_after_ex_date_keys"] += 1
        latest = [row for row in revisions if row["ann_date"] == latest_date]
        latest_periods = {str(row.get("end_date")) for row in latest}
        if any(str(row.get("end_date")) not in latest_periods for row in revisions):
            counts["distinct_fiscal_plan_keys"] += 1
            events.append({
                "instrument": instrument, "ex_date": ex_date,
                "status": "distinct_fiscal_plans",
                "source_fetched_after_ex_date": fetched_after_ex_date,
                "source_plans": [{
                    "announcement_date": row["ann_date"],
                    "fiscal_period_end": row["end_date"],
                    "implementation_announcement_date": row["imp_ann_date"],
                    "record_id": row["record_id"],
                    "gross_cash_per_share": None if pd.isna(row["cash_div_tax"])
                    else float(row["cash_div_tax"]),
                    "after_tax_cash_per_share": None if pd.isna(row["cash_div"])
                    else float(row["cash_div"]),
                    "stock_div_per_share": None if pd.isna(row["stk_div"])
                    else float(row["stk_div"]),
                } for row in sorted(revisions, key=lambda item: (item["ann_date"], item["record_id"]))],
            })
            continue
        if len(latest) != 1:
            counts["ambiguous_latest_keys"] += 1
            events.append({
                "instrument": instrument, "ex_date": ex_date,
                "status": "ambiguous_latest", "announcement_date": latest_date,
                "source_fetched_after_ex_date": fetched_after_ex_date,
                "record_ids": sorted(row["record_id"] for row in latest),
            })
            continue
        row = latest[0]
        gross_missing = bool(pd.isna(row["cash_div_tax"]))
        net_missing = bool(pd.isna(row["cash_div"]))
        if gross_missing and net_missing:
            cash_status = "both_missing"
        elif gross_missing:
            cash_status = "gross_missing"
        elif net_missing:
            cash_status = "net_missing"
        else:
            cash_status = "both_present"
        counts[f"cash_{cash_status}_keys"] += 1

        total = row["stk_div"]
        bonus = row["stk_bo_rate"]
        capitalization = row["stk_co_rate"]
        if pd.isna(total):
            stock_status = "total_missing"
        elif total == 0 and (pd.isna(bonus) or bonus == 0) and (
            pd.isna(capitalization) or capitalization == 0
        ):
            stock_status = "none"
            bonus = 0.0
            capitalization = 0.0
        elif pd.isna(bonus) or pd.isna(capitalization):
            known_total = sum(0.0 if pd.isna(value) else float(value)
                              for value in (bonus, capitalization))
            stock_status = ("null_component_total_explained"
                            if abs(float(total) - known_total) <= 1e-9
                            else "component_unexplained")
        elif abs(float(total) - float(bonus) - float(capitalization)) > 1e-9:
            stock_status = "component_mismatch"
        else:
            stock_status = "components_agree"
        counts[f"stock_{stock_status}_keys"] += 1
        if not pd.isna(bonus) and bonus > 0:
            counts["positive_bonus_needs_face_review_keys"] += 1
        events.append({
            "instrument": instrument, "ex_date": ex_date, "status": "selected",
            "announcement_date": latest_date, "record_id": row["record_id"],
            "source_fetched_after_ex_date": fetched_after_ex_date,
            "record_date": row["record_date"], "implementation_announcement_date": row["imp_ann_date"],
            "gross_cash_per_share": None if gross_missing else float(row["cash_div_tax"]),
            "after_tax_cash_per_share": None if net_missing else float(row["cash_div"]),
            "stock_div_per_share": None if pd.isna(total) else float(total),
            "bonus_shares_per_share": None if pd.isna(bonus) else float(bonus),
            "capitalization_shares_per_share": None if pd.isna(capitalization) else float(capitalization),
            "cash_status": cash_status, "stock_status": stock_status,
            "bonus_face_status": "issuer_review_required" if not pd.isna(bonus)
            and bonus > 0 else "not_applicable",
        })
    report = {
        "record_version": 3, "status": "retrospective_source_diagnostic",
        "announcement_window": [announcement_start.isoformat(), announcement_end.isoformat()],
        "ex_window": [ex_start.isoformat(), ex_end.isoformat()],
        "source_partition_coverage": "unknown_without_empty_response_evidence",
        "issuer_income_approval": "not_provided",
        "partition_count": len(partitions), "implemented_source_rows": implemented_rows,
        "ex_date_key_count": len(candidates), "counts": dict(sorted(counts.items())),
        "partitions": bindings, "events": events,
    }
    if source_snapshot_root is not None:
        snapshots = TushareDependencyStore(source_snapshot_root)
        snapshot_bindings: list[dict[str, Any]] = []
        by_day: dict[date, list[bool]] = defaultdict(list)
        for manifest in snapshots.list_manifests("dividend"):
            query = manifest["query"]
            try:
                announced = date.fromisoformat(query["ann_date"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ContractError("dividend source snapshot has invalid ann_date query") from exc
            if not announcement_start <= announced <= announcement_end:
                continue
            if (set(query) != {"ann_date", "fields"}
                    or set(query["fields"].split(",")) != set(manifest["columns"])):
                raise ContractError("dividend source snapshot has incomplete query fields")
            _, frame = snapshots.read_frame(manifest["generation_id"], dataset="dividend")
            if not frame.empty and set(frame["ann_date"].astype(str)) != {query["ann_date"]}:
                raise ContractError("dividend source snapshot row announcement disagrees")
            by_day[announced].append(frame.empty)
            snapshot_bindings.append({
                "announcement_date": announced.isoformat(),
                "generation_id": manifest["generation_id"],
                "data_sha256": manifest["data_artifact"]["checksum_sha256"],
                "source_fetched_at": manifest["source_fetched_at"],
                "row_count": manifest["row_count"],
            })
        partition_days = set(partitions)
        all_days = {
            announcement_start + timedelta(days=offset)
            for offset in range((announcement_end - announcement_start).days + 1)
        }
        empty_days = {day for day, rows in by_day.items() if rows == [True]}
        conflicts = {
            day for day, rows in by_day.items() if len(rows) != 1 or day in partition_days
        }
        nonempty_unmaterialized = {
            day for day, rows in by_day.items() if rows == [False] and day not in partition_days
        }
        missing = all_days - partition_days - set(by_day)
        complete = not (missing or conflicts or nonempty_unmaterialized)
        report.update({
            "source_partition_coverage": (
                "complete_retrospective_announcement_day_responses" if complete
                else "incomplete_retrospective_announcement_day_responses"
            ),
            "empty_source_response_count": len(empty_days - partition_days),
            "raw_source_responses": snapshot_bindings,
            "missing_announcement_days": sorted(day.isoformat() for day in missing),
            "conflicting_announcement_days": sorted(day.isoformat() for day in conflicts),
            "nonempty_unmaterialized_days": sorted(
                day.isoformat() for day in nonempty_unmaterialized
            ),
        })
    return report
