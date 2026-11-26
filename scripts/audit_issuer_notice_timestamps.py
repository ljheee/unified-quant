#!/usr/bin/env python3
"""Audit the time precision of pinned retrospective issuer notice candidates.

CNINFO sometimes encodes a notice date as 00:00:00. A midnight value is
ambiguous and cannot establish that the notice was public before market open.
This diagnostic does not approve issuer economics or historical vendor vintage.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from uq.errors import ContractError


SHANGHAI = timezone(timedelta(hours=8))
_PAGE_NAME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-2]-page[1-9][0-9]*-[0-9a-f]{16}\.json")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _read_json(path: Path, expected_sha256: str) -> dict[str, Any]:
    if _SHA256.fullmatch(expected_sha256) is None:
        raise ContractError("issuer timestamp input checksum is malformed")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ContractError("issuer timestamp input is unreadable") from exc
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ContractError("issuer timestamp input checksum mismatch")
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ContractError("issuer timestamp input is invalid JSON") from exc
    if not isinstance(document, dict):
        raise ContractError("issuer timestamp input must be an object")
    return document


def _iso_date(value: Any) -> str:
    if not isinstance(value, str):
        raise ContractError("issuer timestamp candidate date is malformed")
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except ValueError as exc:
        raise ContractError("issuer timestamp candidate date is malformed") from exc
    return value


def audit_timestamps(report: dict[str, Any], cache: Path) -> dict[str, Any]:
    """Rehash every query page and bind candidate IDs to raw timestamp values."""
    if (report.get("kind") != "issuer_notice_discovery_diagnostic"
            or report.get("issuer_economic_approval") is not False
            or not isinstance(report.get("query_page_bindings"), list)
            or not report["query_page_bindings"]
            or not isinstance(report.get("results"), list)):
        raise ContractError("issuer timestamp discovery scope is invalid")
    raw_candidates: dict[str, dict[str, Any]] = {}
    files: set[str] = set()
    for binding in report["query_page_bindings"]:
        if not isinstance(binding, dict):
            raise ContractError("issuer timestamp page binding is malformed")
        name, query_sha, response_sha = (binding.get(key) for key in
                                         ("file", "query_sha256", "response_sha256"))
        if (not isinstance(name, str) or _PAGE_NAME.fullmatch(name) is None
                or not isinstance(query_sha, str) or _SHA256.fullmatch(query_sha) is None
                or not isinstance(response_sha, str) or _SHA256.fullmatch(response_sha) is None
                or not name.endswith(f"-{query_sha[:16]}.json") or name in files):
            raise ContractError("issuer timestamp page binding is malformed")
        files.add(name)
        page = cache / name
        if page.is_symlink() or not page.is_file():
            raise ContractError("issuer timestamp query page is unavailable")
        payload = _read_json(page, response_sha)
        entries = payload.get("announcements")
        if entries is None and payload.get("totalAnnouncement") == 0 and payload.get("hasMore") is False:
            entries = []
        if not isinstance(entries, list) or not isinstance(payload.get("hasMore"), bool):
            raise ContractError("issuer timestamp query page is malformed")
        for item in entries:
            if not isinstance(item, dict):
                raise ContractError("issuer timestamp announcement is malformed")
            notice_id = item.get("announcementId")
            if not isinstance(notice_id, str):
                raise ContractError("issuer timestamp announcement ID is malformed")
            previous = raw_candidates.get(notice_id)
            if previous is not None and any(previous.get(field) != item.get(field) for field in
                                             ("announcementTime", "secCode", "adjunctUrl")):
                raise ContractError("issuer timestamp announcement differs across query pages")
            raw_candidates[notice_id] = item
    rows: list[dict[str, Any]] = []
    for result in report["results"]:
        if not isinstance(result, dict) or not isinstance(result.get("candidates"), list):
            raise ContractError("issuer timestamp discovery row is malformed")
        candidates = result["candidates"]
        status = ("single_candidate" if len(candidates) == 1 else
                  "multiple_candidates" if candidates else "no_exact_candidate")
        if result.get("status") != status:
            raise ContractError("issuer timestamp candidate status disagrees")
        instrument, ex_date = result.get("instrument"), _iso_date(result.get("ex_date"))
        if not isinstance(instrument, str) or not instrument:
            raise ContractError("issuer timestamp source instrument is malformed")
        for candidate in candidates:
            if not isinstance(candidate, dict):
                raise ContractError("issuer timestamp candidate is malformed")
            notice_id = candidate.get("announcement_id")
            notice_date = _iso_date(candidate.get("implementation_date"))
            item = raw_candidates.get(notice_id)
            if (not isinstance(notice_id, str) or item is None
                    or item.get("secCode") != candidate.get("matched_sec_code")
                    or candidate.get("url") != "https://static.cninfo.com.cn/" + str(item.get("adjunctUrl"))):
                raise ContractError("issuer timestamp candidate/raw identity disagrees")
            raw_time = item.get("announcementTime")
            if type(raw_time) is not int:
                raise ContractError("issuer timestamp value is malformed")
            try:
                local_time = datetime.fromtimestamp(raw_time / 1000, SHANGHAI)
            except (OverflowError, OSError, ValueError) as exc:
                raise ContractError("issuer timestamp value is out of range") from exc
            if local_time.date().isoformat() != notice_date:
                raise ContractError("issuer timestamp date disagrees with discovery")
            precision = ("midnight_unresolved" if
                         (local_time.hour, local_time.minute, local_time.second,
                          local_time.microsecond) == (0, 0, 0, 0) else "intraday_time")
            rows.append({"instrument": instrument, "ex_date": ex_date,
                         "announcement_id": notice_id, "notice_date": notice_date,
                         "raw_announcement_time_ms": raw_time,
                         "local_time": local_time.isoformat(), "time_precision": precision,
                         "notice_day_relative_to_ex_date": (
                             "before" if notice_date < ex_date else
                             "same" if notice_date == ex_date else "after")})
    rows.sort(key=lambda row: (row["instrument"], row["ex_date"], row["announcement_id"]))
    return {
        "query_page_count": len(files), "candidate_reference_count": len(rows),
        "midnight_unresolved_count": sum(row["time_precision"] == "midnight_unresolved" for row in rows),
        "intraday_time_count": sum(row["time_precision"] == "intraday_time" for row in rows),
        "notice_day_before_ex_date_count": sum(row["notice_day_relative_to_ex_date"] == "before" for row in rows),
        "notice_day_same_as_ex_date_count": sum(row["notice_day_relative_to_ex_date"] == "same" for row in rows),
        "notice_day_after_ex_date_count": sum(row["notice_day_relative_to_ex_date"] == "after" for row in rows),
        "candidates": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--discovery-report", type=Path, required=True)
    parser.add_argument("--discovery-sha256", required=True)
    parser.add_argument("--query-cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    report = _read_json(args.discovery_report, args.discovery_sha256)
    summary = audit_timestamps(report, args.query_cache)
    output = {"kind": "issuer_notice_timestamp_diagnostic", "record_version": 1,
              "discovery_report_sha256": args.discovery_sha256, **summary,
              "historical_supplier_vintage_verified": False,
              "issuer_economic_approval": False,
              "preopen_announcement_availability_verified": False}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as target:
        json.dump(output, target, ensure_ascii=False, sort_keys=True, indent=2)
        target.write("\n")
    print(json.dumps({"out": str(args.out),
                      "sha256": hashlib.sha256(args.out.read_bytes()).hexdigest(),
                      **{key: value for key, value in summary.items() if key != "candidates"}},
                     ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
