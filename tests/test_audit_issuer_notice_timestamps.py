"""Retrospective index timestamps do not automatically prove pre-open access."""

from __future__ import annotations

import hashlib
import json

import pytest

from scripts.audit_issuer_notice_timestamps import audit_timestamps
from uq.errors import ContractError


def _inputs(tmp_path, timestamp: int) -> tuple[dict, object]:
    item = {"announcementId": "9", "secCode": "002300",
            "adjunctUrl": "finalpage/2023-06-28/notice.PDF",
            "announcementTime": timestamp}
    raw = json.dumps({"announcements": [item], "hasMore": False,
                      "totalAnnouncement": 1}).encode("utf-8")
    query_sha = "a" * 64
    name = "2023-06-28-0-page1-" + query_sha[:16] + ".json"
    (tmp_path / name).write_bytes(raw)
    report = {"kind": "issuer_notice_discovery_diagnostic",
              "issuer_economic_approval": False,
              "query_page_bindings": [{"file": name, "query_sha256": query_sha,
                                       "response_sha256": hashlib.sha256(raw).hexdigest()}],
              "results": [{"instrument": "002300.XSHE", "ex_date": "2023-07-05",
                           "status": "single_candidate", "candidates": [{
                               "announcement_id": "9", "implementation_date": "2023-06-28",
                               "matched_sec_code": "002300",
                               "url": "https://static.cninfo.com.cn/" + item["adjunctUrl"]}]}]}
    return report, tmp_path


def test_midnight_is_unresolved_and_intraday_time_is_recorded(tmp_path) -> None:
    report, cache = _inputs(tmp_path, 1687881600000)  # 2023-06-28 00:00 Asia/Shanghai
    midnight = audit_timestamps(report, cache)
    assert midnight["candidate_reference_count"] == 1
    assert midnight["midnight_unresolved_count"] == 1
    assert midnight["notice_day_before_ex_date_count"] == 1
    report, cache = _inputs(tmp_path, 1687941600000)  # 2023-06-28 16:40 Asia/Shanghai
    intraday = audit_timestamps(report, cache)
    assert intraday["intraday_time_count"] == 1
    assert intraday["candidates"][0]["time_precision"] == "intraday_time"


def test_timestamp_audit_rejects_tampered_page_and_wrong_date(tmp_path) -> None:
    report, cache = _inputs(tmp_path, 1687881600000)
    (cache / report["query_page_bindings"][0]["file"]).write_bytes(b"{}")
    with pytest.raises(ContractError, match="checksum mismatch"):
        audit_timestamps(report, cache)
    report, cache = _inputs(tmp_path, 1687795200000)  # previous local day
    with pytest.raises(ContractError, match="date disagrees"):
        audit_timestamps(report, cache)
