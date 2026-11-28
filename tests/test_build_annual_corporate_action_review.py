"""Annual review-v5 compilation keeps audited decisions source-bound."""

from __future__ import annotations

import pytest

from scripts.build_annual_corporate_action_review import _exclusions, _find_cross_document
from uq.errors import ContractError


def test_rights_exclusions_require_complete_coverage():
    report = {
        "kind": "annual_rights_complete_coverage_audit",
        "complete_window_rights_coverage_verified": True,
        "issuer_result_notice_coverage_verified": True,
        "official_events": [
            {"instrument": "600459.XSHG"},
            {"instrument": "300475.XSHE"},
        ],
    }
    assert _exclusions(report) == [
        {
            "instrument": "600459.XSHG",
            "reason": "complete official annual rights-issue table exclusion",
        },
        {
            "instrument": "300475.XSHE",
            "reason": "complete official annual rights-issue table exclusion",
        },
    ]
    report["complete_window_rights_coverage_verified"] = False
    try:
        _exclusions(report)
    except ContractError:
        pass
    else:
        raise AssertionError("incomplete rights coverage was accepted")


def test_cross_document_lookup_rejects_missing_and_ambiguous(tmp_path):
    url = "https://static.cninfo.com.cn/finalpage/2023-07-10/1217254673.PDF"
    with pytest.raises(ContractError):
        _find_cross_document(tmp_path, url)
    source = tmp_path / "sources" / "a"
    source.mkdir(parents=True)
    (source / "issuer-1217254673.pdf").write_bytes(b"pdf")
    assert _find_cross_document(tmp_path, url) == source / "issuer-1217254673.pdf"
    (source / "duplicate-1217254673.pdf").write_bytes(b"pdf")
    with pytest.raises(ContractError):
        _find_cross_document(tmp_path, url)
