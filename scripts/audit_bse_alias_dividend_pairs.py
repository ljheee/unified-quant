#!/usr/bin/env python3
"""Compare retrospective old/new Beijing Exchange dividend source keys.

This audit detects duplicate identities and value disagreements. It never
decides which record, notice, or economic entitlement should be published.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from uq.errors import ContractError

if __package__:
    from .discover_issuer_dividend_notices import load_bse_aliases
else:
    from discover_issuer_dividend_notices import load_bse_aliases


ECONOMIC_FIELDS = (
    "gross_cash_per_share", "after_tax_cash_per_share", "stock_div_per_share",
    "bonus_shares_per_share", "capitalization_shares_per_share", "record_date",
)


def _read_pinned(path: Path, digest: str) -> dict[str, Any]:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ContractError("BSE pair-audit input checksum mismatch")
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ContractError("BSE pair-audit input is invalid JSON") from exc
    if not isinstance(document, dict):
        raise ContractError("BSE pair-audit input must be an object")
    return document


def audit_pairs(
    source: dict[str, Any], discovery: dict[str, Any],
    aliases: dict[str, dict[str, str]],
    *, exchange_suffix: str = ".XBSE",
) -> dict[str, Any]:
    """Bind one exchange's alias pairs to source records and compare values."""
    if exchange_suffix not in {".XBSE", ".XSHE", ".XSHG"}:
        raise ContractError("code alias exchange suffix is invalid")
    if (source.get("status") != "retrospective_source_diagnostic"
            or discovery.get("kind") != "issuer_notice_discovery_diagnostic"
            or discovery.get("issuer_economic_approval") is not False
            or not isinstance(source.get("events"), list)
            or not isinstance(discovery.get("results"), list)):
        raise ContractError("BSE pair-audit inputs have invalid scope")
    events: dict[tuple[str, str], dict[str, Any]] = {}
    for event in source["events"]:
        if not isinstance(event, dict):
            raise ContractError("BSE pair-audit source event is malformed")
        key = (event.get("instrument"), event.get("ex_date"))
        if not all(isinstance(value, str) and value for value in key):
            raise ContractError("BSE pair-audit source key is malformed")
        if key in events:
            raise ContractError("BSE pair-audit source key is duplicated")
        events[key] = event
    results: dict[tuple[str, str], dict[str, Any]] = {}
    for row in discovery["results"]:
        if not isinstance(row, dict):
            raise ContractError("BSE pair-audit discovery row is malformed")
        key = (row.get("instrument"), row.get("ex_date"))
        if not all(isinstance(value, str) and value for value in key):
            raise ContractError("BSE pair-audit discovery key is malformed")
        if key in results:
            raise ContractError("BSE pair-audit discovery key is duplicated")
        results[key] = row
    pairs = []
    for key, row in sorted(results.items()):
        if "paired_legacy_source_instrument" not in row:
            continue
        instrument, ex_date = key
        if not instrument.endswith(exchange_suffix):
            continue
        alias = aliases.get(instrument[:6])
        old_name = row["paired_legacy_source_instrument"]
        old_key = (old_name, ex_date)
        if (alias is None or old_name != f"{alias['old_code']}{exchange_suffix}"
                or old_key not in events or key not in events
                or old_key not in results):
            raise ContractError("BSE pair-audit alias/source identity disagrees")
        old, new = events[old_key], events[key]
        old_row = results[old_key]
        if (old.get("status") != "selected" or new.get("status") != "selected"
                or row.get("source_record_ids") != [new.get("record_id")]
                or row.get("paired_legacy_source_record_ids") != [old.get("record_id")]
                or old_row.get("source_record_ids") != [old.get("record_id")]
                or row.get("implementation_dates") != [new.get("implementation_announcement_date")]
                or row.get("paired_legacy_implementation_dates") != [old.get("implementation_announcement_date")]):
            raise ContractError("BSE pair-audit source records or dates disagree")
        candidates = row.get("candidates")
        if (not isinstance(candidates, list) or not candidates
                or row.get("status") != (
                    "single_candidate" if len(candidates) == 1 else "multiple_candidates"
                ) or any(
            not isinstance(candidate, dict)
            or candidate.get("matched_sec_code") != alias["old_code"]
            or not isinstance(candidate.get("announcement_id"), str)
            for candidate in candidates
        )):
            raise ContractError("BSE pair-audit candidate code disagrees with mapping")
        differences = [field for field in ECONOMIC_FIELDS if old.get(field) != new.get(field)]
        if not differences:
            comparison = "same_stated_values"
        elif all(
            field in {"gross_cash_per_share", "after_tax_cash_per_share"}
            and {old.get(field), new.get(field)} == {None, 0.0}
            for field in differences
        ):
            comparison = "cash_null_vs_zero"
        else:
            comparison = "value_conflict"
        pairs.append({
            "instrument": instrument, "legacy_instrument": old_name, "ex_date": ex_date,
            "new_source_record_id": new["record_id"],
            "legacy_source_record_id": old["record_id"],
            "new_implementation_date": new["implementation_announcement_date"],
            "legacy_implementation_date": old["implementation_announcement_date"],
            "new_values": {field: new.get(field) for field in ECONOMIC_FIELDS},
            "legacy_values": {field: old.get(field) for field in ECONOMIC_FIELDS},
            "different_fields": differences, "comparison": comparison,
            "candidate_status": row["status"],
            "candidate_notice_ids": [candidate["announcement_id"] for candidate in candidates],
        })
    return {
        "pair_count": len(pairs),
        "same_stated_values_count": sum(row["comparison"] == "same_stated_values" for row in pairs),
        "cash_null_vs_zero_count": sum(row["comparison"] == "cash_null_vs_zero" for row in pairs),
        "value_conflict_count": sum(row["comparison"] == "value_conflict" for row in pairs),
        "implementation_date_disagreement_count": sum(
            row["new_implementation_date"] != row["legacy_implementation_date"]
            for row in pairs
        ),
        "pairs": pairs,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-audit", type=Path, required=True)
    parser.add_argument("--source-audit-sha256", required=True)
    parser.add_argument("--mapping-source", type=Path, required=True)
    parser.add_argument("--mapping-sha256", required=True)
    parser.add_argument("--discovery-report", type=Path, required=True)
    parser.add_argument("--discovery-sha256", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    source = _read_pinned(args.source_audit, args.source_audit_sha256)
    discovery = _read_pinned(args.discovery_report, args.discovery_sha256)
    aliases = load_bse_aliases(args.mapping_source, args.mapping_sha256)
    if (discovery.get("source_audit_sha256") != args.source_audit_sha256
            or discovery.get("bse_mapping_source_sha256") != args.mapping_sha256):
        raise ContractError("BSE pair-audit discovery input bindings disagree")
    summary = audit_pairs(source, discovery, aliases)
    report = {"kind": "bse_alias_dividend_pair_diagnostic", "record_version": 1,
              "source_audit_sha256": args.source_audit_sha256,
              "mapping_source_sha256": args.mapping_sha256,
              "discovery_report_sha256": args.discovery_sha256,
              **summary, "economic_approval": False,
              "historical_supplier_vintage_verified": False}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as target:
        json.dump(report, target, ensure_ascii=False, sort_keys=True, indent=2)
        target.write("\n")
    print(json.dumps({"out": str(args.out),
                      "sha256": hashlib.sha256(args.out.read_bytes()).hexdigest(),
                      "pair_count": report["pair_count"],
                      "same_stated_values_count": report["same_stated_values_count"],
                      "cash_null_vs_zero_count": report["cash_null_vs_zero_count"],
                      "value_conflict_count": report["value_conflict_count"]},
                     ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
