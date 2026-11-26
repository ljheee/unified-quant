"""Retrospective issuer discovery is complete, exact and non-authorizing."""

from __future__ import annotations

import json

import pytest

from scripts.discover_issuer_dividend_notices import (
    TERMS, candidate_report, fetch_day, source_requests,
)
from uq.errors import ContractError


def _source() -> dict:
    return {
        "status": "retrospective_source_diagnostic",
        "events": [
            {"instrument": "002300.XSHE", "ex_date": "2023-07-05", "status": "selected",
             "record_id": "a" * 64, "implementation_announcement_date": "2023-06-28"},
            {"instrument": "600188.XSHG", "ex_date": "2023-07-17",
             "status": "distinct_fiscal_plans", "source_plans": [
                 {"record_id": "b" * 64, "implementation_announcement_date": "2023-07-10"},
                 {"record_id": "c" * 64, "implementation_announcement_date": "2023-07-11"},
             ]},
        ],
    }


def test_source_requests_retain_every_distinct_fiscal_plan() -> None:
    rows = source_requests(_source(), ex_start="2023-07-01", ex_end="2023-07-31")
    assert len(rows) == 2
    assert rows[1]["source_record_ids"] == ["b" * 64, "c" * 64]
    assert rows[1]["implementation_dates"] == ["2023-07-10", "2023-07-11"]
    source = _source()
    source["events"][1]["source_plans"][1]["record_id"] = "b" * 64
    with pytest.raises(ContractError, match="duplicate.*record ID"):
        source_requests(source, ex_start="2023-07-01", ex_end="2023-07-31")


def test_candidate_report_requires_exact_code_date_and_implementation_title() -> None:
    requests = source_requests(_source(), ex_start="2023-07-01", ex_end="2023-07-31")
    pages = [
        {"day": "2023-06-28", "complete": True, "announcements": [
            {"secCode": "002300", "announcementTitle": "2022年年度<em>分红派息实施公告</em>",
             "announcementId": "1", "adjunctUrl": "finalpage/2023-06-28/notice.PDF"},
            {"secCode": "002300", "announcementTitle": "权益分派实施公告",
             "announcementId": "2", "adjunctUrl": "finalpage/2023-06-29/wrong.PDF"},
            {"secCode": "002301", "announcementTitle": "权益分派实施公告",
             "announcementId": "3", "adjunctUrl": "finalpage/2023-06-28/wrong.PDF"},
            {"secCode": "002300", "announcementTitle": "实施权益分派期间暂停转股公告",
             "announcementId": "4", "adjunctUrl": "finalpage/2023-06-28/wrong.PDF"},
            {"secCode": "002300", "announcementTitle": "权益分派实施后调整回购价格上限的公告",
             "announcementId": "8", "adjunctUrl": "finalpage/2023-06-28/related.PDF"},
            {"secCode": "002300", "announcementTitle": "利润分配方案实施公告",
             "announcementId": "7", "adjunctUrl": "finalpage/2023-06-28/second.PDF"},
        ]},
        {"day": "2023-07-10", "complete": True, "announcements": [
            {"secCode": "600188", "announcementTitle": "权益分派实施公告",
             "announcementId": "5", "adjunctUrl": "finalpage/2023-07-10/first.PDF"},
        ]},
        {"day": "2023-07-11", "complete": True, "announcements": [
            {"secCode": "600188", "announcementTitle": "权益分派实施公告",
             "announcementId": "6", "adjunctUrl": "finalpage/2023-07-11/second.PDF"},
        ]},
    ]
    pages = [{**page, "term": term,
              "announcements": page["announcements"] if term == TERMS[0] else []}
             for page in pages for term in TERMS]
    result = candidate_report(requests, pages)
    assert result[0]["status"] == "multiple_candidates"
    assert result[0]["candidates"][0]["announcement_id"] == "1"
    assert len(result[0]["candidates"]) == 2
    assert result[1]["status"] == "multiple_candidates"
    assert len(result[1]["candidates"]) == 2
    with pytest.raises(ContractError, match="query day or term is missing"):
        candidate_report(requests, pages[:2])


def test_fetch_day_caches_complete_pages_and_refuses_truncation(tmp_path) -> None:
    calls: list[int] = []

    def post(query: dict[str, str]) -> bytes:
        number = int(query["pageNum"])
        calls.append(number)
        return json.dumps({"announcements": [{"page": number}],
                           "hasMore": number == 1, "totalAnnouncement": 2}).encode()

    for _ in range(2):
        result = fetch_day("2023-06-28", "权益分派实施公告", cache=tmp_path,
                           post=post, max_pages=2, delay_seconds=0)
        assert [row["page"] for row in result[0]["announcements"]] == [1, 2]
    assert calls == [1, 2]
    with pytest.raises(ContractError, match="page cap"):
        fetch_day("2023-06-29", "权益分派实施公告", cache=tmp_path,
                  post=post, max_pages=1, delay_seconds=0)


def test_fetch_day_accepts_vendor_null_for_verified_zero_results(tmp_path) -> None:
    def empty(_query: dict[str, str]) -> bytes:
        return b'{"announcements":null,"hasMore":false,"totalAnnouncement":0}'

    pages = fetch_day("2023-05-27", "分红派息实施公告", cache=tmp_path,
                      post=empty, max_pages=2, delay_seconds=0)
    assert pages[0]["complete"] is True
    assert pages[0]["announcements"] == []


def test_fetch_day_does_not_cache_invalid_page_shape(tmp_path) -> None:
    with pytest.raises(ContractError, match="invalid page shape"):
        fetch_day("2023-05-27", "实施公告", cache=tmp_path,
                  post=lambda _query: b'{"announcements":null,"hasMore":true,"totalAnnouncement":1}',
                  max_pages=2, delay_seconds=0)
    assert list(tmp_path.iterdir()) == []
