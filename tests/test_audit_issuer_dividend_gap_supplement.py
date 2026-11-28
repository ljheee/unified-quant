"""Source and PDF boundaries for retrospective issuer notice supplements."""

from __future__ import annotations

import hashlib

import pytest

from scripts.audit_issuer_dividend_gap_supplement import audit_supplement
from uq.errors import ContractError


def _inputs(tmp_path):
    key = "000419.XSHE"
    raw = b"%PDF-1.4\nsynthetic"
    (tmp_path / f"{key}.pdf").write_bytes(raw)
    event = {"instrument": key, "ex_date": "2023-08-04", "status": "selected",
             "record_id": "a" * 64, "record_date": "2023-08-03",
             "implementation_announcement_date": "2023-07-28",
             "gross_cash_per_share": 0.15, "stock_div_per_share": 0.0,
             "capitalization_shares_per_share": 0.0}
    source = {"status": "retrospective_source_diagnostic", "events": [event]}
    discovery = {"kind": "issuer_notice_discovery_diagnostic",
                 "source_audit_sha256": "b" * 64,
                 "results": [{"instrument": key, "ex_date": "2023-08-04",
                              "status": "no_exact_candidate", "candidates": [],
                              "source_record_ids": ["a" * 64],
                              "implementation_dates": ["2023-07-28"]}]}
    entry = {"instrument": key, "ex_date": "2023-08-04", "record_id": "a" * 64,
             "record_date": "2023-08-03", "implementation_date": "2023-07-28",
             "url": "https://disc.static.szse.cn/finalpage/2023-07-28/a.PDF",
             "file": f"{key}.pdf", "sha256": hashlib.sha256(raw).hexdigest(),
             "stated_cash": "1.5", "stated_cash_unit": "per_10_shares",
             "cash_anchor": "每10股派1.5元", "record_date_anchor": "股权登记日2023年8月3日",
             "ex_date_anchor": "除权除息日2023年8月4日"}
    manifest = {"kind": "issuer_dividend_gap_supplement_input", "record_version": 1,
                "entries": [entry]}
    text = "000419 每10股派1.5元 股权登记日2023年8月3日 除权除息日2023年8月4日"
    return source, discovery, manifest, text


def test_matching_official_pdf_stays_diagnostic(tmp_path):
    source, discovery, manifest, pdf_text = _inputs(tmp_path)
    report = audit_supplement(source, discovery, manifest, source_sha256="b" * 64,
                              pdf_root=tmp_path, text_reader=lambda _: pdf_text)
    assert report["checked_count"] == 1
    assert report["entries"][0]["gross_cash_per_share"] == "0.15"
    assert report["issuer_economic_approval"] is False
    assert report["historical_supplier_vintage_verified"] is False
    assert report["full_window_coverage_verified"] is False


def test_issuer_website_pdf_is_accepted_but_other_host_is_not(tmp_path):
    source, discovery, manifest, pdf_text = _inputs(tmp_path)
    manifest["entries"][0]["url"] = "https://www.crecg.com/article.pdf"
    report = audit_supplement(source, discovery, manifest, source_sha256="b" * 64,
                              pdf_root=tmp_path, text_reader=lambda _: pdf_text)
    assert report["checked_count"] == 1
    manifest["entries"][0]["url"] = "https://example.com/article.pdf"
    with pytest.raises(ContractError):
        audit_supplement(source, discovery, manifest, source_sha256="b" * 64,
                         pdf_root=tmp_path, text_reader=lambda _: pdf_text)


@pytest.mark.parametrize("change", ["source_value", "found_status", "pdf_bytes",
                                    "url_port", "cash_anchor", "duplicate_key",
                                    "malformed_key"])
def test_supplement_rejects_lineage_and_evidence_drift(tmp_path, change):
    source, discovery, manifest, pdf_text = _inputs(tmp_path)
    entry = manifest["entries"][0]
    if change == "source_value":
        source["events"][0]["gross_cash_per_share"] = 0.25
    elif change == "found_status":
        discovery["results"][0]["status"] = "single_candidate"
    elif change == "pdf_bytes":
        (tmp_path / "000419.XSHE.pdf").write_bytes(b"%PDF-1.4\nchanged")
    elif change == "url_port":
        entry["url"] = entry["url"].replace(".cn/", ".cn:444/")
    elif change == "cash_anchor":
        entry["cash_anchor"] = "每10股派9.9元"
    elif change == "duplicate_key":
        manifest["entries"].append(entry.copy())
    elif change == "malformed_key":
        entry["ex_date"] = ["2023-08-04"]
    with pytest.raises(ContractError):
        audit_supplement(source, discovery, manifest, source_sha256="b" * 64,
                         pdf_root=tmp_path, text_reader=lambda _: pdf_text)
