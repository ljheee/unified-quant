#!/usr/bin/env python3
"""Audit prior prices when a security enters the governed universe.

The report uses later-fetched raw daily snapshots to diagnose existing facts.
It cannot certify what a provider published before the historical open.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import uuid
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from uq.backtest.execution_facts import ExecutionFactsStore
from uq.contracts.gate_contracts import canonical_json, sha256_json
from uq.contracts.index_membership import IndexMembershipStore
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


_DAILY_FIELDS = "ts_code,trade_date,close,pre_close"
_SUFFIX = {"XSHG": "SH", "XSHE": "SZ", "XBSE": "BJ"}


def _daily_prices(day: str, manifest: dict[str, Any], frame: pd.DataFrame) -> dict[str, tuple[float, float]]:
    if manifest["query"] != {"trade_date": day.replace("-", ""), "fields": _DAILY_FIELDS}:
        raise ContractError(f"daily snapshot query does not match {day}")
    if set(frame) != set(_DAILY_FIELDS.split(",")) or frame.empty:
        raise ContractError(f"daily snapshot for {day} lacks exact price fields")
    prices: dict[str, tuple[float, float]] = {}
    for row in frame.itertuples(index=False):
        if (not isinstance(row.ts_code, str)
                or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", row.ts_code)
                or str(row.trade_date) != day.replace("-", "")):
            raise ContractError(f"daily snapshot for {day} has an invalid key")
        if row.ts_code in prices:
            raise ContractError(f"daily snapshot for {day} repeats a security")
        try:
            close, pre_close = float(row.close), float(row.pre_close)
        except (TypeError, ValueError) as exc:
            raise ContractError(f"daily snapshot for {day} has an invalid price") from exc
        if not all(math.isfinite(value) and value > 0 for value in (close, pre_close)):
            raise ContractError(f"daily snapshot for {day} has an invalid price")
        prices[row.ts_code] = close, pre_close
    return prices


def compare_reentries(
    *, previous_day: str, target_day: str, previous_members: pd.DataFrame,
    target_members: pd.DataFrame, facts: pd.DataFrame,
    previous_daily: dict[str, tuple[float, float]],
    target_daily: dict[str, tuple[float, float]],
) -> dict[str, Any]:
    """Classify newly eligible facts against retrospective previous-day prices."""
    try:
        if date.fromisoformat(previous_day) >= date.fromisoformat(target_day):
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ContractError("reentry days are invalid or not increasing") from exc
    for label, members in (("previous", previous_members), ("target", target_members)):
        if list(members.columns) != ["instrument"] or members["instrument"].duplicated().any():
            raise ContractError(f"{label} membership keys are invalid")
    required = {"date", "instrument", "raw_previous_close", "limit_reference_price"}
    if not required <= set(facts) or facts.duplicated(["date", "instrument"]).any():
        raise ContractError("execution fact keys are invalid")
    sessions = sorted(set(facts["date"]))
    if target_day not in sessions or sessions.index(target_day) == 0 or sessions[sessions.index(target_day) - 1] != previous_day:
        raise ContractError("reentry days must be adjacent execution fact sessions")
    previous = set(previous_members["instrument"])
    current = set(target_members["instrument"])
    first_seen = facts.groupby("instrument", sort=False)["date"].min().to_dict()
    target_facts = facts.loc[facts["date"].eq(target_day)].set_index("instrument")
    rows: list[dict[str, Any]] = []
    for instrument in sorted(current - previous):
        match = re.fullmatch(r"([0-9]{6})\.(XSHG|XSHE|XBSE)", instrument)
        if match is None:
            raise ContractError("membership contains an invalid security")
        code = f"{match[1]}.{_SUFFIX[match[2]]}"
        fact = target_facts.loc[instrument] if instrument in target_facts.index else None
        prior_price = previous_daily.get(code)
        target_price = target_daily.get(code)
        raw = None if fact is None else float(fact["raw_previous_close"])
        reference = None if fact is None else float(fact["limit_reference_price"])
        if fact is not None and (not math.isfinite(raw) or raw <= 0
                                 or not math.isfinite(reference) or reference <= 0):
            raise ContractError("reentry execution fact prices are invalid")
        prior_close = None if prior_price is None else prior_price[0]
        target_pre_close = None if target_price is None else target_price[1]
        had_prior_fact = instrument in first_seen and first_seen[instrument] < target_day
        rows.append({
            "instrument": instrument,
            "fact_kind": "returning" if had_prior_fact else "first_observation",
            "fact_present": fact is not None,
            "fact_raw_previous_close_cny": raw,
            "fact_limit_reference_price_cny": reference,
            "previous_daily_close_cny": prior_close,
            "target_daily_pre_close_cny": target_pre_close,
            "raw_matches_previous_daily_close": (
                None if raw is None or prior_close is None else
                math.isclose(raw, prior_close, rel_tol=0, abs_tol=0.005)
            ),
            "reference_matches_target_daily_pre_close": (
                None if reference is None or target_pre_close is None else
                math.isclose(reference, target_pre_close, rel_tol=0, abs_tol=0.005)
            ),
            "previous_close_matches_target_pre_close": (
                None if prior_close is None or target_pre_close is None else
                math.isclose(prior_close, target_pre_close, rel_tol=0, abs_tol=0.005)
            ),
        })
    summary = {
        "new_member_count": len(rows),
        "first_observation_count": sum(row["fact_kind"] == "first_observation" for row in rows),
        "returning_count": sum(row["fact_kind"] == "returning" for row in rows),
        "missing_fact_count": sum(not row["fact_present"] for row in rows),
        "missing_previous_daily_count": sum(row["previous_daily_close_cny"] is None for row in rows),
        "missing_target_daily_count": sum(row["target_daily_pre_close_cny"] is None for row in rows),
        "raw_prior_mismatch_count": sum(row["raw_matches_previous_daily_close"] is False for row in rows),
        "reference_mismatch_count": sum(row["reference_matches_target_daily_pre_close"] is False for row in rows),
        "source_exdate_difference_count": sum(row["previous_close_matches_target_pre_close"] is False for row in rows),
    }
    return {"summary": summary, "rows": rows}


def audit(
    *, membership_root: Path, universe_id: str, facts_root: Path, facts_generation: str,
    snapshot_root: Path, previous_daily_generation: str, target_daily_generation: str,
    previous_day: str, target_day: str,
) -> dict[str, Any]:
    membership = IndexMembershipStore(membership_root)
    prior_snapshot, prior_members = membership.as_of(universe_id, date.fromisoformat(previous_day))
    target_snapshot, target_members = membership.as_of(universe_id, date.fromisoformat(target_day))
    prior_members_manifest = membership.read_manifest(universe_id, prior_snapshot)
    target_members_manifest = membership.read_manifest(universe_id, target_snapshot)
    facts_manifest, facts = ExecutionFactsStore(facts_root).read(facts_generation)
    source = TushareDependencyStore(snapshot_root)
    prior_manifest, prior_frame = source.read_frame(previous_daily_generation, dataset="daily")
    target_manifest, target_frame = source.read_frame(target_daily_generation, dataset="daily")
    compared = compare_reentries(
        previous_day=previous_day, target_day=target_day,
        previous_members=prior_members, target_members=target_members, facts=facts,
        previous_daily=_daily_prices(previous_day, prior_manifest, prior_frame),
        target_daily=_daily_prices(target_day, target_manifest, target_frame),
    )
    payload = {
        "record_version": 1,
        "kind": "execution_membership_reentry_prior_close_audit",
        "status": "retrospective_diagnostic_only",
        "historical_vendor_vintage_verified": False,
        "code_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "lock_sha256": hashlib.sha256((Path(__file__).resolve().parents[1] / "uv.lock").read_bytes()).hexdigest(),
        "previous_day": previous_day,
        "target_day": target_day,
        "universe_id": universe_id,
        "membership_bindings": [
            {"snapshot_date": day.isoformat(), "generation_id": manifest["generation_id"],
             "members_checksum_sha256": manifest["members_artifact"]["checksum_sha256"],
             "visible_from": manifest["visible_from"]}
            for day, manifest in ((prior_snapshot, prior_members_manifest),
                                  (target_snapshot, target_members_manifest))
        ],
        "facts_generation_id": facts_generation,
        "facts_manifest_digest_sha256": facts_manifest["manifest_digest_sha256"],
        "daily_bindings": [
            {"generation_id": manifest["generation_id"], "query": manifest["query"],
             "data_checksum_sha256": manifest["data_artifact"]["checksum_sha256"],
             "source_fetched_at": manifest["source_fetched_at"]}
            for manifest in (prior_manifest, target_manifest)
        ],
        **compared,
    }
    payload["generation_id"] = sha256_json(payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--membership-root", type=Path, required=True)
    parser.add_argument("--universe-id", required=True)
    parser.add_argument("--facts-root", type=Path, required=True)
    parser.add_argument("--facts-generation", required=True)
    parser.add_argument("--snapshot-root", type=Path, required=True)
    parser.add_argument("--previous-daily-generation", required=True)
    parser.add_argument("--target-daily-generation", required=True)
    parser.add_argument("--previous-day", required=True)
    parser.add_argument("--target-day", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    report = audit(
        membership_root=args.membership_root, universe_id=args.universe_id,
        facts_root=args.facts_root, facts_generation=args.facts_generation,
        snapshot_root=args.snapshot_root,
        previous_daily_generation=args.previous_daily_generation,
        target_daily_generation=args.target_daily_generation,
        previous_day=args.previous_day, target_day=args.target_day,
    )
    content = canonical_json(report) + b"\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.out.is_symlink():
        raise ContractError("reentry audit output must not be a symlink")
    if args.out.exists():
        if args.out.read_bytes() != content:
            raise ContractError("immutable reentry audit output has different content")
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
                    raise ContractError("immutable reentry audit output has different content")
        finally:
            staging.unlink(missing_ok=True)
    print(json.dumps({"out": str(args.out), "generation_id": report["generation_id"],
                      "summary": report["summary"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
