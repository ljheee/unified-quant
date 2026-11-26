"""Official BSE listing dates bound the retrospective dividend scope."""

from __future__ import annotations

import pytest

from scripts.audit_bse_mapping_against_exchange import compare_mapping, official_rows
from uq.errors import ContractError


def _inputs() -> tuple[dict, dict, dict, dict]:
    official = {
        "835185": {"new_code": "920185", "list_date": "2020-07-27", "name": "贝特瑞"},
        "836547": {"new_code": "920547", "list_date": "2023-12-12", "name": "无锡晶海"},
    }
    mapping = {"kind": "bse_code_mapping_source_diagnostic", "rows": [
        {"o_code": "835185.BJ", "n_code": "920185.BJ", "list_date": "20200727",
         "name": "贝特瑞"},
        {"o_code": "836547.BJ", "n_code": "920547.BJ", "list_date": "20231212",
         "name": "晶海股份"},
    ]}
    discovery = {"kind": "issuer_notice_discovery_diagnostic",
                 "bse_mapping_source_sha256": "a" * 64, "results": [
                     {"instrument": "835185.XBSE", "ex_date": "2023-05-22",
                      "status": "no_exact_candidate", "source_record_ids": ["old"]},
                     {"instrument": "836547.XBSE", "ex_date": "2023-06-02",
                      "status": "no_exact_candidate", "source_record_ids": ["later"]},
                     {"instrument": "430073.XBSE", "ex_date": "2023-06-02",
                      "status": "no_exact_candidate", "source_record_ids": ["absent"]},
                 ]}
    pairs = {"kind": "bse_alias_dividend_pair_diagnostic",
             "mapping_source_sha256": "a" * 64,
             "discovery_report_sha256": "b" * 64,
             "pair_count": 1, "pairs": [
                 {"legacy_instrument": "835185.XBSE", "ex_date": "2023-05-22"},
             ]}
    return official, mapping, discovery, pairs


def test_parse_official_table_and_ignore_footnote() -> None:
    raw = ("<table><tr><th>序号</th><th>证券简称</th><th>上市日期</th>"
           "<th>旧代码</th><th>新代码</th></tr>"
           "<tr><td>1</td><td><span>贝特瑞</span></td><td>2020/7/27</td>"
           "<td>835185</td><td>920185</td></tr>"
           "<tr><td colspan='5'>注：精选层平移</td></tr></table>").encode("utf-8")
    assert official_rows(raw) == {
        "835185": {"new_code": "920185", "list_date": "2020-07-27", "name": "贝特瑞"}}


def test_compare_mapping_classifies_later_listing_without_excluding_absent_code() -> None:
    official, mapping, discovery, pairs = _inputs()
    result = compare_mapping(official, mapping, discovery, pairs,
                             mapping_sha256="a" * 64, discovery_sha256="b" * 64)
    assert result["code_and_listing_date_match_count"] == 2
    assert result["name_difference_count"] == 1
    assert result["paired_old_source_count"] == 1
    assert result["unpaired_categories"]["official_listing_after_ex_date"] == 1
    assert result["unpaired_categories"]["absent_from_official_mapping"] == 1
    assert result["unpaired_bse_source_count"] == 2


def test_compare_mapping_rejects_changed_official_code_or_date() -> None:
    official, mapping, discovery, pairs = _inputs()
    official["836547"]["list_date"] = "2023-05-01"
    with pytest.raises(ContractError, match="tables disagree"):
        compare_mapping(official, mapping, discovery, pairs,
                        mapping_sha256="a" * 64, discovery_sha256="b" * 64)
