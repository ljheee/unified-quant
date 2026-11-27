"""Issuer code changes must not create a second dividend entitlement."""

from __future__ import annotations

import hashlib

import pytest

from scripts.audit_listing_alias_dividend_pairs import audit_listing_pairs
from uq.errors import ContractError


def _inputs(tmp_path) -> tuple[dict, dict, dict, dict, str]:
    old = {"instrument": "300114.XSHE", "ex_date": "2023-06-06",
           "status": "selected", "record_id": "a" * 64,
           "implementation_announcement_date": "2023-05-31",
           "gross_cash_per_share": 0.03, "after_tax_cash_per_share": 0.03,
           "stock_div_per_share": 0.0, "bonus_shares_per_share": 0.0,
           "capitalization_shares_per_share": 0.0, "record_date": "2023-06-05"}
    new = {**old, "instrument": "302132.XSHE", "record_id": "b" * 64}
    source = {"status": "retrospective_source_diagnostic", "events": [old, new]}
    candidate = {"announcement_id": "9", "matched_sec_code": "300114",
                 "url": "https://static.cninfo.com.cn/finalpage/2023-05-31/notice.PDF"}
    old_row = {"instrument": old["instrument"], "ex_date": old["ex_date"],
               "source_record_ids": [old["record_id"]],
               "implementation_dates": [old["implementation_announcement_date"]],
               "status": "single_candidate", "candidates": [candidate]}
    new_row = {"instrument": new["instrument"], "ex_date": new["ex_date"],
               "source_record_ids": [new["record_id"]],
               "implementation_dates": [new["implementation_announcement_date"]],
               "paired_legacy_source_instrument": old["instrument"],
               "paired_legacy_source_record_ids": [old["record_id"]],
               "paired_legacy_implementation_dates": [old["implementation_announcement_date"]],
               "status": "single_candidate", "candidates": [candidate]}
    discovery = {"kind": "issuer_notice_discovery_diagnostic",
                 "issuer_economic_approval": False,
                 "listing_lineage_bindings": [{"source_sha256": "c" * 64,
                                              "old_code": old["instrument"],
                                              "new_code": new["instrument"],
                                              "cutover_date": "2025-02-17"}],
                 "results": [old_row, new_row]}
    pdf = b"%PDF-one-issuer-notice" * 10
    digest = hashlib.sha256(pdf).hexdigest()
    capture_rows = []
    for row in (old_row, new_row):
        name = f"{row['instrument']}-{row['ex_date']}-9.pdf"
        (tmp_path / name).write_bytes(pdf)
        capture_rows.append({"instrument": row["instrument"], "ex_date": row["ex_date"],
                             "status": "captured", "candidate": candidate,
                             "pdf": {"file": name, "sha256": digest}})
    capture = {"kind": "issuer_notice_pdf_capture_diagnostic",
               "discovery_report_sha256": "d" * 64, "results": capture_rows}
    aliases = {new["instrument"]: {"old_code": old["instrument"],
                                   "cutover_date": "2025-02-17",
                                   "source_sha256": "c" * 64}}
    return source, discovery, capture, aliases, digest


def test_listing_alias_audit_binds_one_pdf_and_same_economic_values(tmp_path) -> None:
    source, discovery, capture, aliases, digest = _inputs(tmp_path)
    summary = audit_listing_pairs(source, discovery, capture, aliases,
                                  discovery_sha256="d" * 64, pdf_cache=tmp_path)
    assert summary["pair_count"] == 1
    assert summary["same_stated_values_count"] == 1
    assert summary["implementation_date_disagreement_count"] == 0
    assert summary["pairs"][0]["issuer_pdf_sha256"] == digest


def test_listing_alias_audit_rejects_changed_source_or_pdf(tmp_path) -> None:
    source, discovery, capture, aliases, _ = _inputs(tmp_path)
    discovery["results"][1]["paired_legacy_source_record_ids"] = ["e" * 64]
    with pytest.raises(ContractError, match="source records or dates disagree"):
        audit_listing_pairs(source, discovery, capture, aliases,
                            discovery_sha256="d" * 64, pdf_cache=tmp_path)
    source, discovery, capture, aliases, _ = _inputs(tmp_path)
    (tmp_path / capture["results"][1]["pdf"]["file"]).write_bytes(b"%PDF-tampered")
    with pytest.raises(ContractError, match="PDF checksum mismatch"):
        audit_listing_pairs(source, discovery, capture, aliases,
                            discovery_sha256="d" * 64, pdf_cache=tmp_path)
