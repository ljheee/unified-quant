#!/usr/bin/env python3
"""Audit issuer-backed code-change dividend pairs without merging economics."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from uq.errors import ContractError

if __package__:
    from .audit_bse_alias_dividend_pairs import _read_pinned, audit_pairs
    from .discover_issuer_dividend_notices import load_listing_lineage_aliases
else:
    from audit_bse_alias_dividend_pairs import _read_pinned, audit_pairs
    from discover_issuer_dividend_notices import load_listing_lineage_aliases


def audit_listing_pairs(
    source: dict[str, Any], discovery: dict[str, Any], capture: dict[str, Any],
    listing_aliases: dict[str, dict[str, str]], *, discovery_sha256: str,
    pdf_cache: Path,
) -> dict[str, Any]:
    expected = [
        {"source_sha256": alias["source_sha256"], "old_code": alias["old_code"],
         "new_code": new, "cutover_date": alias["cutover_date"]}
        for new, alias in sorted(listing_aliases.items())
    ]
    if (not expected or discovery.get("kind") != "issuer_notice_discovery_diagnostic"
            or discovery.get("listing_lineage_bindings") != expected
            or capture.get("kind") != "issuer_notice_pdf_capture_diagnostic"
            or capture.get("discovery_report_sha256") != discovery_sha256
            or not isinstance(capture.get("results"), list)
            or not isinstance(discovery.get("results"), list)):
        raise ContractError("listing alias audit input bindings disagree")
    capture_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for row in capture["results"]:
        if not isinstance(row, dict):
            raise ContractError("listing alias capture row is malformed")
        key = (row.get("instrument"), row.get("ex_date"))
        if key in capture_by_key:
            raise ContractError("listing alias capture key is duplicated")
        capture_by_key[key] = row
    discovery_by_key = {
        (row["instrument"], row["ex_date"]): row for row in discovery["results"]
    }
    summaries = []
    for suffix in sorted({new[6:] for new in listing_aliases}):
        alias_map = {new[:6]: {"old_code": alias["old_code"][:6]}
                     for new, alias in listing_aliases.items() if new.endswith(suffix)}
        summaries.append(audit_pairs(source, discovery, alias_map,
                                     exchange_suffix=suffix))
    pairs = [pair for summary in summaries for pair in summary["pairs"]]
    if len(pairs) != sum(summary["pair_count"] for summary in summaries):
        raise ContractError("listing alias pair count disagrees")
    for pair in pairs:
        new_key = (pair["instrument"], pair["ex_date"])
        old_key = (pair["legacy_instrument"], pair["ex_date"])
        new_row, old_row = discovery_by_key[new_key], discovery_by_key[old_key]
        if (new_row.get("status") != "single_candidate"
                or old_row.get("status") != "single_candidate"
                or len(new_row["candidates"]) != 1 or len(old_row["candidates"]) != 1
                or new_row["candidates"][0]["announcement_id"]
                != old_row["candidates"][0]["announcement_id"]
                or new_row["candidates"][0]["url"] != old_row["candidates"][0]["url"]):
            raise ContractError("listing alias issuer notice differs across source codes")
        captured = [capture_by_key.get(key) for key in (new_key, old_key)]
        if any(row is None or row.get("status") != "captured" for row in captured):
            raise ContractError("listing alias issuer PDF capture is missing")
        checksums = []
        for row in captured:
            if (not isinstance(row.get("candidate"), dict)
                    or row["candidate"].get("announcement_id")
                    != new_row["candidates"][0]["announcement_id"]
                    or not isinstance(row.get("pdf"), dict)
                    or not isinstance(row["pdf"].get("file"), str)
                    or not isinstance(row["pdf"].get("sha256"), str)
                    or re.fullmatch(r"[0-9]{6}\.(?:XSHE|XSHG|XBSE)-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]+\.pdf",
                                    row["pdf"]["file"]) is None
                    or row["pdf"]["file"] != (
                        f"{row['instrument']}-{row['ex_date']}-"
                        f"{new_row['candidates'][0]['announcement_id']}.pdf")):
                raise ContractError("listing alias issuer PDF binding disagrees")
            path = pdf_cache / row["pdf"]["file"]
            if path.is_symlink() or not path.is_file():
                raise ContractError("listing alias issuer PDF is unavailable")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != row["pdf"]["sha256"]:
                raise ContractError("listing alias issuer PDF checksum mismatch")
            checksums.append(digest)
        if checksums[0] != checksums[1]:
            raise ContractError("listing alias issuer PDF bytes differ")
        pair["issuer_pdf_sha256"] = checksums[0]
        pair["listing_lineage_source_sha256"] = listing_aliases[pair["instrument"]]["source_sha256"]
    return {
        "pair_count": len(pairs),
        "same_stated_values_count": sum(pair["comparison"] == "same_stated_values" for pair in pairs),
        "cash_null_vs_zero_count": sum(pair["comparison"] == "cash_null_vs_zero" for pair in pairs),
        "value_conflict_count": sum(pair["comparison"] == "value_conflict" for pair in pairs),
        "implementation_date_disagreement_count": sum(
            pair["new_implementation_date"] != pair["legacy_implementation_date"]
            for pair in pairs),
        "pairs": pairs,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source-audit", "discovery-report", "capture-report"):
        parser.add_argument(f"--{name}", type=Path, required=True)
        parser.add_argument(f"--{name}-sha256", required=True)
    parser.add_argument("--listing-lineage-report", type=Path, action="append", required=True)
    parser.add_argument("--listing-lineage-sha256", action="append", required=True)
    parser.add_argument("--pdf-cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if len(args.listing_lineage_report) != len(args.listing_lineage_sha256):
        parser.error("listing lineage reports and checksums must be supplied together")
    source = _read_pinned(args.source_audit, args.source_audit_sha256)
    discovery = _read_pinned(args.discovery_report, args.discovery_report_sha256)
    capture = _read_pinned(args.capture_report, args.capture_report_sha256)
    aliases = load_listing_lineage_aliases(list(zip(
        args.listing_lineage_report, args.listing_lineage_sha256)))
    if (discovery.get("source_audit_sha256") != args.source_audit_sha256
            or capture.get("discovery_report_sha256") != args.discovery_report_sha256):
        raise ContractError("listing alias source/discovery/capture checksums disagree")
    summary = audit_listing_pairs(source, discovery, capture, aliases,
                                  discovery_sha256=args.discovery_report_sha256,
                                  pdf_cache=args.pdf_cache)
    report = {"kind": "listing_code_alias_dividend_pair_diagnostic", "record_version": 1,
              "source_audit_sha256": args.source_audit_sha256,
              "discovery_report_sha256": args.discovery_report_sha256,
              "capture_report_sha256": args.capture_report_sha256,
              "listing_lineage_source_sha256": args.listing_lineage_sha256,
              **summary, "issuer_economic_approval": False,
              "historical_supplier_vintage_verified": False}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as target:
        json.dump(report, target, ensure_ascii=False, sort_keys=True, indent=2)
        target.write("\n")
    print(json.dumps({"out": str(args.out),
                      "sha256": hashlib.sha256(args.out.read_bytes()).hexdigest(),
                      "pair_count": report["pair_count"],
                      "same_stated_values_count": report["same_stated_values_count"]},
                     ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
