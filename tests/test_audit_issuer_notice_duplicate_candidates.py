"""Two index IDs may point to one PDF without approving an economic event."""

from __future__ import annotations

import hashlib

import pytest

from scripts.audit_issuer_notice_duplicate_candidates import audit_duplicate_candidates
from uq.errors import ContractError


def _inputs(tmp_path):
    key, old = "920395.XBSE", "836395.XBSE"
    raw = b"%PDF-1.4\nissuer notice"
    candidates, pdfs = [], []
    for ident in ("1217737731", "1217759428"):
        name = f"{key}-{ident}.pdf"
        (tmp_path / name).write_bytes(raw)
        pdfs.append({"announcement_id": ident, "file": name,
                     "sha256": hashlib.sha256(raw).hexdigest()})
        candidates.append({"announcement_id": ident, "matched_sec_code": old[:6],
                           "implementation_date": "2023-08-31",
                           "url": f"https://static.cninfo.com.cn/finalpage/2023-08-31/{ident}.PDF",
                           "title": "2023年半年度权益分派实施公告"})
    source = {"status": "retrospective_source_diagnostic", "events": [{
        "instrument": key, "ex_date": "2023-09-08", "record_id": "a" * 64,
        "status": "selected", "implementation_announcement_date": "2023-08-31",
    }]}
    discovery = {"kind": "issuer_notice_discovery_diagnostic",
                 "source_audit_sha256": "b" * 64,
                 "results": [{"instrument": key, "ex_date": "2023-09-08",
                              "source_record_ids": ["a" * 64],
                              "implementation_dates": ["2023-08-31"],
                              "status": "multiple_candidates", "candidates": candidates,
                              "paired_legacy_source_instrument": old}]}
    manifest = {"kind": "issuer_notice_duplicate_candidate_input", "record_version": 1,
                "entries": [{"instrument": key, "ex_date": "2023-09-08",
                             "record_id": "a" * 64, "pdfs": pdfs}]}
    return source, discovery, manifest


def test_identical_pdf_bytes_keep_both_index_ids_and_no_approval(tmp_path):
    source, discovery, manifest = _inputs(tmp_path)
    report = audit_duplicate_candidates(source, discovery, manifest,
                                        source_sha256="b" * 64, pdf_root=tmp_path,
                                        text_reader=lambda _: "证券代码：836395 权益分派实施公告")
    assert report["checked_count"] == 1
    assert len(report["checked"][0]["candidates"]) == 2
    assert report["economic_approval"] is False
    assert report["historical_supplier_vintage_verified"] is False


@pytest.mark.parametrize("change", ["different_bytes", "tampered_bytes", "wrong_id",
                                    "wrong_alias", "wrong_source", "missing_text_code",
                                    "duplicate_key", "wrong_host"])
def test_duplicate_candidate_audit_rejects_nonidentical_or_unbound_files(tmp_path, change):
    source, discovery, manifest = _inputs(tmp_path)
    spec = manifest["entries"][0]["pdfs"][1]
    text = "证券代码：836395 权益分派实施公告"
    if change == "different_bytes":
        raw = b"%PDF-1.4\ndifferent issuer notice"
        (tmp_path / spec["file"]).write_bytes(raw)
        spec["sha256"] = hashlib.sha256(raw).hexdigest()
    elif change == "tampered_bytes":
        (tmp_path / spec["file"]).write_bytes(b"%PDF-1.4\ntampered")
    elif change == "wrong_id":
        spec["announcement_id"] = "wrong"
    elif change == "wrong_alias":
        discovery["results"][0]["paired_legacy_source_instrument"] = "839999.XBSE"
    elif change == "wrong_source":
        manifest["entries"][0]["record_id"] = "c" * 64
    elif change == "missing_text_code":
        text = "证券代码：839999 权益分派实施公告"
    elif change == "duplicate_key":
        manifest["entries"].append(manifest["entries"][0].copy())
    else:
        discovery["results"][0]["candidates"][1]["url"] = "https://example.com/finalpage/2023-08-31/1217759428.PDF"
    with pytest.raises(ContractError):
        audit_duplicate_candidates(source, discovery, manifest,
                                   source_sha256="b" * 64, pdf_root=tmp_path,
                                   text_reader=lambda _: text)
