"""Legacy and normalized BSE rows remain distinct until economic review."""

from __future__ import annotations

import pytest

from scripts.audit_bse_alias_dividend_pairs import audit_pairs
from uq.errors import ContractError


def _inputs() -> tuple[dict, dict, dict]:
    old = {"instrument": "835185.XBSE", "ex_date": "2023-05-22", "status": "selected",
           "record_id": "a" * 64, "implementation_announcement_date": "2023-05-16",
           "gross_cash_per_share": 0.0, "after_tax_cash_per_share": 0.0,
           "stock_div_per_share": 0.5, "bonus_shares_per_share": 0.5,
           "capitalization_shares_per_share": None, "record_date": "2023-05-19"}
    new = {**old, "instrument": "920185.XBSE", "record_id": "b" * 64,
           "implementation_announcement_date": "2023-05-15",
           "gross_cash_per_share": None, "after_tax_cash_per_share": None}
    source = {"status": "retrospective_source_diagnostic", "events": [old, new]}
    discovery = {"kind": "issuer_notice_discovery_diagnostic",
                 "issuer_economic_approval": False, "results": [
                     {"instrument": old["instrument"], "ex_date": old["ex_date"],
                      "source_record_ids": [old["record_id"]],
                      "status": "no_exact_candidate", "candidates": []},
                     {"instrument": new["instrument"], "ex_date": new["ex_date"],
                      "source_record_ids": [new["record_id"]],
                      "implementation_dates": [new["implementation_announcement_date"]],
                      "paired_legacy_source_instrument": old["instrument"],
                      "paired_legacy_source_record_ids": [old["record_id"]],
                      "paired_legacy_implementation_dates": [old["implementation_announcement_date"]],
                      "status": "single_candidate", "candidates": [
                          {"announcement_id": "9", "matched_sec_code": "835185"},
                      ]},
                 ]}
    aliases = {"920185": {"old_code": "835185", "list_date": "2020-07-27"}}
    return source, discovery, aliases


def test_audit_pairs_reports_null_vs_zero_without_approving_duplicate() -> None:
    source, discovery, aliases = _inputs()
    report = audit_pairs(source, discovery, aliases)
    assert report["pair_count"] == 1
    assert report["cash_null_vs_zero_count"] == 1
    assert report["value_conflict_count"] == 0
    assert report["implementation_date_disagreement_count"] == 1
    assert report["pairs"][0]["legacy_source_record_id"] == "a" * 64
    assert report["pairs"][0]["candidate_notice_ids"] == ["9"]


def test_audit_pairs_refuses_changed_mapping_or_source_binding() -> None:
    source, discovery, aliases = _inputs()
    discovery["results"][1]["paired_legacy_source_record_ids"] = ["c" * 64]
    with pytest.raises(ContractError, match="source records or dates disagree"):
        audit_pairs(source, discovery, aliases)
    source, discovery, aliases = _inputs()
    aliases["920185"]["old_code"] = "999999"
    with pytest.raises(ContractError, match="alias/source identity disagrees"):
        audit_pairs(source, discovery, aliases)


def test_audit_pairs_refuses_malformed_keys_and_candidates() -> None:
    source, discovery, aliases = _inputs()
    source["events"][0]["instrument"] = None
    with pytest.raises(ContractError, match="source key is malformed"):
        audit_pairs(source, discovery, aliases)
    source, discovery, aliases = _inputs()
    discovery["results"][1]["candidates"] = [None]
    with pytest.raises(ContractError, match="candidate code disagrees"):
        audit_pairs(source, discovery, aliases)
    source, discovery, aliases = _inputs()
    discovery["results"][1]["candidates"] = []
    with pytest.raises(ContractError, match="candidate code disagrees"):
        audit_pairs(source, discovery, aliases)


def test_bse_pair_audit_ignores_other_exchange_code_lineages() -> None:
    source, discovery, aliases = _inputs()
    discovery["results"].append({"instrument": "302132.XSHE", "ex_date": "2023-06-06",
                                 "paired_legacy_source_instrument": "300114.XSHE",
                                 "status": "single_candidate", "candidates": []})
    assert audit_pairs(source, discovery, aliases)["pair_count"] == 1
