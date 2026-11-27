"""Paired correction evidence stays bound to source, candidates and PDF bytes."""

from __future__ import annotations

import hashlib

import pytest

from scripts.audit_issuer_notice_corrections import audit_corrections
from uq.errors import ContractError


def _inputs(tmp_path, case_type="date_correction"):
    key = "002866.XSHE" if case_type == "date_correction" else "688516.XSHG"
    ex_date = "2023-05-16" if case_type == "date_correction" else "2023-07-04"
    record_date = "2023-05-15" if case_type == "date_correction" else "2023-07-03"
    implementation = "2023-05-09" if case_type == "date_correction" else "2023-06-28"
    gross = "0.04" if case_type == "date_correction" else "1.5963"
    candidates = []
    bindings = {}
    for role, suffix in (("original", "01"), ("correction", "02")):
        raw = b"%PDF-1.4\n" + suffix.encode()
        name = f"{key}-{suffix}.pdf"
        (tmp_path / name).write_bytes(raw)
        ident = "121" + suffix
        title = "权益分派实施更正公告" if role == "correction" else "权益分派实施公告"
        candidates.append({"announcement_id": ident, "matched_sec_code": key[:6],
                           "implementation_date": implementation, "title": title,
                           "url": f"https://static.cninfo.com.cn/{ident}.PDF"})
        bindings[role] = {"announcement_id": ident, "file": name,
                          "sha256": hashlib.sha256(raw).hexdigest()}
    source = {"status": "retrospective_source_diagnostic", "events": [{
        "instrument": key, "ex_date": ex_date, "status": "selected",
        "record_id": "a" * 64, "record_date": record_date,
        "implementation_announcement_date": implementation,
        "gross_cash_per_share": float(gross),
    }]}
    discovery = {"kind": "issuer_notice_discovery_diagnostic",
                 "source_audit_sha256": "b" * 64,
                 "results": [{"instrument": key, "ex_date": ex_date,
                              "status": "multiple_candidates", "candidates": candidates,
                              "source_record_ids": ["a" * 64],
                              "implementation_dates": [implementation]}]}
    entry = {"instrument": key, "ex_date": ex_date, "record_id": "a" * 64,
             "record_date": record_date, "gross_cash_per_share": gross,
             "case_type": case_type, **bindings}
    if case_type == "date_correction":
        entry.update({"original_cash_anchor": "每10股派发现金股利0.40元人民币",
                      "original_wrong_record_date_anchor": "股权登记日2022年5月15日",
                      "original_wrong_ex_date_anchor": "除权除息日2022年5月16日",
                      "corrected_record_date_anchor": "股权登记日2023年5月15日",
                      "corrected_ex_date_anchor": "除权除息日2023年5月16日",
                      "unchanged_terms_anchor": "除上述更正内容外公告其他内容不变"})
        texts = {"01": "每10股派发现金股利0.40元人民币 股权登记日2022年5月15日 除权除息日2022年5月16日",
                 "02": "股权登记日2023年5月15日 除权除息日2023年5月16日 除上述更正内容外公告其他内容不变"}
    else:
        entry.update({"original_cash_anchor": "每股现金红利1.5963元含税",
                      "original_reference_anchor": "前收盘价格-1.5963元/股",
                      "corrected_reference_anchor": "前收盘价格-1.5885元/股",
                      "unchanged_terms_anchor": "除以上更正内容外原公告其他内容不变"})
        texts = {"01": "每股现金红利1.5963元含税 前收盘价格-1.5963元/股",
                 "02": "前收盘价格-1.5885元/股 除以上更正内容外原公告其他内容不变"}
    manifest = {"kind": "issuer_notice_correction_input", "record_version": 1,
                "entries": [entry]}
    return source, discovery, manifest, texts


@pytest.mark.parametrize("case_type", ["date_correction", "reference_price_correction"])
def test_original_and_correction_bindings_stay_diagnostic(tmp_path, case_type):
    source, discovery, manifest, texts = _inputs(tmp_path, case_type)
    report = audit_corrections(source, discovery, manifest, source_sha256="b" * 64,
                               pdf_root=tmp_path,
                               text_reader=lambda path: texts[path.stem[-2:]])
    assert report["checked_count"] == 1
    assert report["checked"][0]["gross_cash_per_share"] == manifest["entries"][0]["gross_cash_per_share"]
    assert report["economic_approval"] is False
    assert report["historical_supplier_vintage_verified"] is False


@pytest.mark.parametrize("change", ["gross", "wrong_candidate", "pdf_bytes", "missing_anchor",
                                    "single_status", "wrong_role", "duplicate_key"])
def test_correction_audit_rejects_wrong_lineage_or_evidence(tmp_path, change):
    source, discovery, manifest, texts = _inputs(tmp_path)
    entry = manifest["entries"][0]
    if change == "gross":
        entry["gross_cash_per_share"] = "0.05"
    elif change == "wrong_candidate":
        entry["correction"]["announcement_id"] = "wrong"
    elif change == "pdf_bytes":
        (tmp_path / entry["original"]["file"]).write_bytes(b"%PDF-1.4\ntampered")
    elif change == "missing_anchor":
        entry["corrected_ex_date_anchor"] = "除权除息日2023年5月17日"
    elif change == "single_status":
        discovery["results"][0]["status"] = "single_candidate"
    elif change == "wrong_role":
        entry["original"], entry["correction"] = entry["correction"], entry["original"]
    else:
        manifest["entries"].append(entry.copy())
    with pytest.raises(ContractError):
        audit_corrections(source, discovery, manifest, source_sha256="b" * 64,
                          pdf_root=tmp_path,
                          text_reader=lambda path: texts[path.stem[-2:]])
