"""Complete annual rights-issue coverage must match official source tables."""

from __future__ import annotations

import copy

import pytest

from scripts.audit_annual_rights_coverage import audit_annual_rights_coverage
from uq.errors import ContractError


SSE = """\
上市公司配股
Allotment in 2023
股票代码       股票简称            股权登记日             除权除息日             配股上市日                  配股价                配股比例
 Code    Security Name   Registration Date    Ex-Date       Right Issue Listing   Right Issue Price   Right Issue Ratio

600081    东风科技             2023. 08. 01      2023. 08. 10      2023. 08. 24            9. 590             0. 3000
600459    贵研铂业             2022. 12. 13      2022. 12. 22      2023. 01. 04           10. 910             0. 3000
601916    浙商银行             2023. 06. 14      2023. 06. 27      2023. 07. 06            2. 020             0. 3000
"""

SZSE = """\
4. 配股
RIGHTS ISSUES
代码      股票名称     配股价      实际配股数               集资金额           除权日期         配股上市交易日                     配股方案
 Code    Stock     Price   Rts Issue         Funds Raised      Ex-Date     Listed Date                Particulars

300475   香农芯创      10.07      37 565 767     378 287 273.69   02/16/2023    03/03/2023   每10股配1股, Rts 1 for 10 @ 10.07

000049   德赛电池      21.16      85 251 672   1 803 925 379.52   12/08/2023    12/25/2023   每10股配3股, Rts 3 for 10 @ 21.16

合计 Total
"""


def _tdx_report():
    pairs = [
        ("600459", "2022-12-22"),
        ("300475", "2023-02-16"),
        ("601916", "2023-06-27"),
        ("600081", "2023-08-10"),
        ("000049", "2023-12-08"),
    ]
    return {
        "kind": "retrospective_annual_rights_tdx_candidate",
        "status": "diagnostic_only_no_pit_or_independent_quality",
        "evidence": [
            {
                "symbol": symbol,
                "target_date": ex_date,
                "target_rows": [{"category": 1, "peigu": 3.0}],
            }
            for symbol, ex_date in pairs
        ],
    }


def _issuer_result_report():
    return {
        "kind": "annual_rights_issuer_result_crosscheck_v1",
        "rows": [
            {
                "symbol": evidence["symbol"],
                "target_ex_date": evidence["target_date"],
                "issuer_success_term_found": True,
                "issuer_ex_date_term_found": True,
                "issuer_result_notice_pdf_path": "rights.pdf",
                "issuer_result_notice_pdf_sha256": "a" * 64,
            }
            for evidence in _tdx_report()["evidence"]
        ],
    }


def test_complete_official_tables_match_tdx_candidates():
    report = audit_annual_rights_coverage(
        SSE,
        SZSE,
        _tdx_report(),
        _issuer_result_report(),
        window_start="2022-12-22",
        window_end="2023-12-29",
    )
    assert report["event_count"] == 5
    assert report["complete_window_rights_coverage_verified"] is True
    assert {(row["instrument"], row["ex_date"]) for row in report["official_events"]} == {
        ("600459.XSHG", "2022-12-22"),
        ("300475.XSHE", "2023-02-16"),
        ("601916.XSHG", "2023-06-27"),
        ("600081.XSHG", "2023-08-10"),
        ("000049.XSHE", "2023-12-08"),
    }
    assert report["historical_open_visibility_verified"] is False
    assert report["issuer_result_notice_coverage_verified"] is True


@pytest.mark.parametrize(
    "change",
    ["missing_tdx", "missing_issuer_result", "extra_official", "outside_window"],
)
def test_drift_is_rejected(change):
    tdx = _tdx_report()
    issuer_result = _issuer_result_report()
    sse = SSE
    start = "2022-12-22"
    if change == "missing_tdx":
        tdx["evidence"].pop()
    elif change == "missing_issuer_result":
        issuer_result["rows"].pop()
    elif change == "extra_official":
        sse = SSE + (
            "600000    浦发银行             2023. 01. 01      2023. 01. 02      "
            "2023. 01. 10            1.000             0.1000\n"
        )
    else:
        start = "2022-12-23"
    with pytest.raises(ContractError):
        audit_annual_rights_coverage(
            sse,
            SZSE,
            copy.deepcopy(tdx),
            copy.deepcopy(issuer_result),
            window_start=start,
            window_end="2023-12-29",
        )
