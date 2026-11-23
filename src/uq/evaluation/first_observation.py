"""Retrospective prior-close diagnostics for newly observed execution names.

TDX pages fetched later can supply a candidate prior raw close, but cannot
prove which vendor version was visible at a historical session open.
"""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Mapping

import pandas as pd

from ..errors import ContractError
from .metrics import session_dates


def first_observation_targets(facts: pd.DataFrame, *, window_start: str) -> list[dict[str, Any]]:
    """Locate the first fact row for names added after the window began."""
    required = {"date", "instrument", "raw_previous_close"}
    if not isinstance(facts, pd.DataFrame) or facts.empty or required - set(facts):
        raise ContractError("first-observation audit requires execution fact rows")
    dates = session_dates(facts["date"].drop_duplicates().tolist(), label="execution fact dates")
    start = session_dates([window_start], label="execution fact window")[0]
    if min(dates) != start or facts.duplicated(["date", "instrument"]).any():
        raise ContractError("first-observation facts disagree with their window or keys")
    earliest = facts.groupby("instrument", sort=False)["date"].transform("min")
    first = facts.loc[facts["date"].eq(earliest) & facts["date"].gt(start)]
    rows = []
    for row in first.itertuples(index=False):
        value = row.raw_previous_close
        if isinstance(value, bool):
            raise ContractError("first-observation fact previous close is invalid")
        try:
            previous = float(value)
        except (TypeError, ValueError) as exc:
            raise ContractError("first-observation fact previous close is invalid") from exc
        if not math.isfinite(previous) or previous <= 0:
            raise ContractError("first-observation fact previous close is invalid")
        if not isinstance(row.instrument, str) or not row.instrument:
            raise ContractError("first-observation instrument is invalid")
        rows.append({"date": row.date, "instrument": row.instrument,
                     "fact_raw_previous_close_cny": previous})
    return sorted(rows, key=lambda item: (item["date"], item["instrument"]))


def audit_tdx_prior_closes(
    targets: list[dict[str, Any]], bars: pd.DataFrame,
    *, source_preclose: Mapping[tuple[str, str], float | None],
) -> dict[str, Any]:
    """Compare one last pre-decision TDX bar per target with retrospective Tushare."""
    if not targets or not isinstance(bars, pd.DataFrame):
        raise ContractError("prior-close audit requires targets and a TDX bar frame")
    if not bars.empty and {"session_date", "instrument", "close"} - set(bars):
        raise ContractError("TDX prior-close rows lack required fields")
    target_keys = {(item["date"], item["instrument"]) for item in targets}
    if len(target_keys) != len(targets):
        raise ContractError("duplicate first-observation target")
    target_names = {item["instrument"] for item in targets}
    grouped: dict[str, list[tuple[str, float]]] = {}
    if not bars.empty:
        dates = session_dates(bars["session_date"].tolist(), label="TDX bar dates")
        for day, name, raw_close in zip(dates, bars["instrument"], bars["close"]):
            if not isinstance(name, str) or name not in target_names:
                raise ContractError("TDX prior-close response has an unrequested instrument")
            if isinstance(raw_close, bool):
                raise ContractError("TDX prior close is invalid")
            try:
                close = float(raw_close)
            except (TypeError, ValueError) as exc:
                raise ContractError("TDX prior close is invalid") from exc
            if not math.isfinite(close) or close <= 0:
                raise ContractError("TDX prior close is invalid")
            grouped.setdefault(name, []).append((day, close))
        for name, values in grouped.items():
            values.sort(key=lambda item: item[0])
            if len({day for day, _ in values}) != len(values):
                raise ContractError(f"duplicate TDX prior-close session for {name}")
    if set(source_preclose) != target_keys:
        raise ContractError("Tushare reference keys differ from first-observation targets")
    rows: list[dict[str, Any]] = []
    for target in targets:
        day, name = target["date"], target["instrument"]
        session_dates([day], label="first-observation target date")
        candidates = grouped.get(name, [])
        prior = next((item for item in reversed(candidates) if item[0] < day), None)
        reference = source_preclose[(day, name)]
        if reference is not None:
            if isinstance(reference, bool):
                raise ContractError("Tushare reference prior close is invalid")
            try:
                reference = float(reference)
            except (TypeError, ValueError) as exc:
                raise ContractError("Tushare reference prior close is invalid") from exc
            if not math.isfinite(reference) or reference <= 0:
                raise ContractError("Tushare reference prior close is invalid")
        close = None if prior is None else prior[1]
        matches = None if close is None or reference is None else math.isclose(
            close, reference, rel_tol=0., abs_tol=0.005,
        )
        rows.append({
            "date": day, "instrument": name,
            "fact_raw_previous_close_cny": target["fact_raw_previous_close_cny"],
            "tdx_prior_session": None if prior is None else prior[0],
            "tdx_prior_close_cny": close,
            "tushare_stk_limit_pre_close_cny": reference,
            "tdx_matches_tushare_reference": matches,
        })
    summary = {
        "target_count": len(rows),
        "tdx_prior_found": sum(row["tdx_prior_session"] is not None for row in rows),
        "tdx_prior_missing": sum(row["tdx_prior_session"] is None for row in rows),
        "tdx_tushare_reference_matches": sum(row["tdx_matches_tushare_reference"] is True for row in rows),
        "tdx_tushare_reference_differs": sum(row["tdx_matches_tushare_reference"] is False for row in rows),
        "tushare_reference_missing": sum(row["tushare_stk_limit_pre_close_cny"] is None for row in rows),
    }
    return {"rows": rows, "summary": summary}


def reconcile_cash_exdate_differences(
    audit_rows: list[dict[str, Any]], events: pd.DataFrame,
) -> list[dict[str, Any]]:
    """Explain raw-close/reference gaps with earlier announced cash ex-dates.

    This checks a numerical candidate only. Retrospectively fetched disclosures
    do not prove their historical provider vintage or open-time availability.
    """
    needed = {
        "record_id", "instrument", "ann_date", "imp_ann_date", "ex_date", "div_proc",
        "cash_div_tax", "stk_div", "stk_bo_rate", "stk_co_rate",
    }
    if not isinstance(events, pd.DataFrame) or (not events.empty and needed - set(events)):
        raise ContractError("cash ex-date reconciliation requires dividend event fields")
    differences = [row for row in audit_rows if row.get("tdx_matches_tushare_reference") is False]
    if len({(row["date"], row["instrument"]) for row in differences}) != len(differences):
        raise ContractError("cash ex-date reconciliation has duplicate audit keys")
    result = []
    for row in differences:
        day, name = row["date"], row["instrument"]
        matches = events.loc[
            events["instrument"].eq(name) & events["ex_date"].eq(day)
            & events["div_proc"].eq("实施")
        ] if not events.empty else events
        visible_candidates = matches.loc[
            matches["ann_date"].lt(day) & matches["imp_ann_date"].lt(day)
        ] if not matches.empty else matches
        evidence: dict[str, Any] = {
            "date": day, "instrument": name,
            "tdx_prior_close_cny": row["tdx_prior_close_cny"],
            "tushare_stk_limit_pre_close_cny": row["tushare_stk_limit_pre_close_cny"],
            "implemented_ex_date_events": len(matches),
            "earlier_announced_events": len(visible_candidates),
            "status": "unresolved", "record_id": None,
            "ann_date": None, "imp_ann_date": None,
            "cash_div_tax_cny_per_share": None, "cash_adjusted_candidate_cny": None,
        }
        if len(matches) > 1 or len(visible_candidates) > 1:
            evidence["status"] = "ambiguous_events"
        elif not visible_candidates.empty:
            evidence["status"] = "unresolved"
        elif not matches.empty:
            evidence["status"] = "not_announced_before_session"
        else:
            evidence["status"] = "no_implemented_ex_date_event"
        if len(visible_candidates) == 1 and len(matches) == 1:
            event = visible_candidates.iloc[0]
            try:
                cash = Decimal(str(event["cash_div_tax"]))
                raw = Decimal(str(row["tdx_prior_close_cny"]))
                reference = Decimal(str(row["tushare_stk_limit_pre_close_cny"]))
                share_rates = [
                    Decimal(str(value)) for value in (
                        event["stk_div"], event["stk_bo_rate"], event["stk_co_rate"]
                    ) if value is not None and not pd.isna(value)
                ]
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ContractError("cash ex-date event or price is not numeric") from exc
            if (not cash.is_finite() or cash <= 0 or not raw.is_finite() or raw <= 0
                    or not reference.is_finite() or reference <= 0
                    or any(not rate.is_finite() or rate < 0 for rate in share_rates)):
                raise ContractError("cash ex-date event or price is invalid")
            if not any(rate > 0 for rate in share_rates):
                candidate = (raw - cash).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                evidence.update({
                    "record_id": event["record_id"],
                    "ann_date": event["ann_date"], "imp_ann_date": event["imp_ann_date"],
                    "cash_div_tax_cny_per_share": float(cash),
                    "cash_adjusted_candidate_cny": float(candidate),
                    "status": "cash_ex_date_consistent" if abs(candidate - reference) <= Decimal("0.005")
                    else "unresolved",
                })
        result.append(evidence)
    return result
