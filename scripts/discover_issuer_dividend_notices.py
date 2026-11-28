#!/usr/bin/env python3
"""Discover retrospective issuer implementation notices without approving them.

Queries CNINFO by implementation-notice day and caches each raw response. An
exact code/date/title match is only a PDF candidate: no tax amount, historical
supplier vintage, or economic event is approved by this script.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any, Callable

from uq.errors import ContractError


QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
LANDING_URL = "https://www.cninfo.com.cn/new/commonUrl?url=disclosure/list/notice"
TERMS = ("权益分派实施公告", "分红派息实施公告", "实施公告")
_DISTRIBUTION_TITLE = re.compile(
    r"权益.{0,4}(?:分派|分配)|分红|派息|利润分(?:配|派)|现金红利|股息分派|红利分派|(?:年度|半年度|季度).{0,20}资本公积金转增股本"
)
_RELATED_ONLY_TITLE = re.compile(
    r"暂停转股|调整.*(?:转股|回购|价格|上限|数量)|要约.*价格调整|实施.*后.*调整|提示性公告|说明公告|重整|破产"
)
_CODE = re.compile(r"([0-9]{6})\.(?:XSHG|XSHE|XBSE)")


def _iso_date(value: Any) -> str:
    if not isinstance(value, str):
        raise ContractError("issuer notice source date must be ISO text")
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except ValueError as exc:
        raise ContractError("issuer notice source date must be ISO text") from exc
    return value


def source_requests(source: dict[str, Any], *, ex_start: str, ex_end: str) -> list[dict[str, Any]]:
    """List source keys and exact implementation dates, including split plans."""
    if source.get("status") != "retrospective_source_diagnostic":
        raise ContractError("issuer notice discovery requires a retrospective dividend audit")
    start, end = _iso_date(ex_start), _iso_date(ex_end)
    if start > end:
        raise ContractError("issuer notice ex-date window is reversed")
    requests: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for event in source.get("events", []):
        instrument, ex_date = event.get("instrument"), _iso_date(event.get("ex_date"))
        if not isinstance(instrument, str) or _CODE.fullmatch(instrument) is None:
            raise ContractError("issuer notice source instrument is invalid")
        if not start <= ex_date <= end:
            continue
        key = (instrument, ex_date)
        if key in seen:
            raise ContractError("duplicate issuer notice source key")
        seen.add(key)
        if event.get("status") == "selected":
            plans = [{"record_id": event.get("record_id"),
                      "implementation_announcement_date": event.get("implementation_announcement_date")}]
        elif event.get("status") == "distinct_fiscal_plans":
            plans = event.get("source_plans")
        else:
            raise ContractError("issuer notice source key is unresolved")
        if not isinstance(plans, list) or not plans:
            raise ContractError("issuer notice source plans are missing")
        ids: set[str] = set()
        days: set[str] = set()
        for plan in plans:
            record_id = plan.get("record_id")
            if not isinstance(record_id, str) or not re.fullmatch(r"[0-9a-f]{64}", record_id):
                raise ContractError("issuer notice source record ID is invalid")
            if record_id in ids:
                raise ContractError("duplicate issuer notice source record ID")
            ids.add(record_id)
            days.add(_iso_date(plan.get("implementation_announcement_date")))
        requests.append({"instrument": instrument, "ex_date": ex_date,
                         "source_record_ids": sorted(ids), "implementation_dates": sorted(days)})
    if not requests:
        raise ContractError("issuer notice ex-date window has no source events")
    return sorted(requests, key=lambda item: (item["instrument"], item["ex_date"]))


def load_bse_aliases(path: Path, expected_sha256: str) -> dict[str, dict[str, str]]:
    """Validate a pinned retrospective 920-to-original-code source table."""
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ContractError("BSE code mapping checksum mismatch")
    try:
        source = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ContractError("BSE code mapping source is invalid JSON") from exc
    if (not isinstance(source, dict)
            or source.get("kind") != "bse_code_mapping_source_diagnostic"
            or source.get("provider") != "tushare.pro"
            or source.get("endpoint") != "bse_mapping"
            or source.get("query") != {}
            or source.get("historical_vintage_verified") is not False
            or not isinstance(source.get("rows"), list)
            or type(source.get("row_count")) is not int
            or not 1 <= source["row_count"] <= 300
            or source["row_count"] != len(source["rows"])):
        raise ContractError("BSE code mapping source has an invalid scope")
    aliases: dict[str, dict[str, str]] = {}
    old_codes: set[str] = set()
    for row in source["rows"]:
        if not isinstance(row, dict) or not all(isinstance(row.get(key), str) for key in
                                            ("o_code", "n_code", "list_date")):
            raise ContractError("BSE code mapping row is malformed")
        old, new = row["o_code"], row["n_code"]
        if (re.fullmatch(r"[0-9]{6}\.BJ", old) is None
                or re.fullmatch(r"920[0-9]{3}\.BJ", new) is None
                or old == new or old in old_codes or new in aliases):
            raise ContractError("BSE code mapping has invalid or duplicate codes")
        try:
            listed = date.fromisoformat(f"{row['list_date'][:4]}-{row['list_date'][4:6]}-{row['list_date'][6:]}")
        except ValueError as exc:
            raise ContractError("BSE code mapping list date is invalid") from exc
        if row["list_date"] != listed.strftime("%Y%m%d"):
            raise ContractError("BSE code mapping list date is invalid")
        old_codes.add(old)
        aliases[new[:6]] = {"old_code": old[:6], "list_date": listed.isoformat()}
    return aliases


def load_listing_lineage_aliases(
    bindings: list[tuple[Path, str]],
) -> dict[str, dict[str, str]]:
    """Validate pinned issuer-backed code changes for retrospective matching."""
    aliases: dict[str, dict[str, str]] = {}
    old_codes: set[str] = set()
    for path, expected_sha256 in bindings:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ContractError("issuer code lineage checksum mismatch")
        try:
            source = json.loads(raw)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ContractError("issuer code lineage is invalid JSON") from exc
        if (not isinstance(source, dict)
                or source.get("kind") != "historical_listing_code_lineage_diagnostic"
                or source.get("record_version") != 1
                or source.get("historical_vendor_vintage_verified") is not False
                or not isinstance(source.get("issuer_notices"), list)
                or not source["issuer_notices"]):
            raise ContractError("issuer code lineage has an invalid scope")
        old, new = source.get("old_code"), source.get("new_code")
        if (not isinstance(old, str) or _CODE.fullmatch(old) is None
                or not isinstance(new, str) or _CODE.fullmatch(new) is None
                or old == new or old.split(".", 1)[1] != new.split(".", 1)[1]
                or new in aliases or old in old_codes):
            raise ContractError("issuer code lineage has invalid or duplicate codes")
        cutover = _iso_date(source.get("code_change_date"))
        for notice in source["issuer_notices"]:
            if (not isinstance(notice, dict) or not isinstance(notice.get("path"), str)
                    or not isinstance(notice.get("sha256"), str)
                    or re.fullmatch(r"[0-9a-f]{64}", notice["sha256"]) is None):
                raise ContractError("issuer code lineage notice binding is malformed")
            notice_path = Path(notice["path"])
            if notice_path.is_symlink() or not notice_path.is_file():
                raise ContractError("issuer code lineage notice is unavailable")
            notice_bytes = notice_path.read_bytes()
            if (not notice_bytes.startswith(b"%PDF-")
                    or hashlib.sha256(notice_bytes).hexdigest() != notice["sha256"]):
                raise ContractError("issuer code lineage notice checksum mismatch")
        old_codes.add(old)
        aliases[new] = {"old_code": old, "cutover_date": cutover,
                        "source_sha256": expected_sha256}
    return aliases


def _normalized_title(value: Any) -> str:
    if not isinstance(value, str):
        raise ContractError("issuer announcement title is malformed")
    return html.unescape(re.sub(r"<[^>]*>", "", value))


def candidate_report(
    requests: list[dict[str, Any]], pages: list[dict[str, Any]],
    *, bse_aliases: dict[str, dict[str, str]] | None = None,
    listing_aliases: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Match a complete set of cached pages to source code and notice date."""
    by_day: dict[str, list[dict[str, Any]]] = {}
    terms_by_day: dict[str, set[str]] = {}
    for page in pages:
        day = _iso_date(page.get("day"))
        term = page.get("term")
        announcements = page.get("announcements")
        if term not in TERMS or not isinstance(announcements, list) or page.get("complete") is not True:
            raise ContractError("issuer notice query page is incomplete")
        by_day.setdefault(day, []).extend(announcements)
        terms_by_day.setdefault(day, set()).add(term)
    results = []
    source_by_key = {(row["instrument"], row["ex_date"]): row for row in requests}
    for request in requests:
        instrument = request["instrument"]
        code = instrument.split(".", 1)[0]
        alias = (bse_aliases or {}).get(code) if instrument.endswith(".XBSE") else None
        listing_alias = (listing_aliases or {}).get(instrument)
        if alias is not None and listing_alias is not None:
            raise ContractError("issuer code aliases overlap")
        if alias is not None and (request["ex_date"] >= "2025-05-06"
                                  or alias["list_date"] > request["ex_date"]):
            raise ContractError("BSE legacy alias is outside its verified time window")
        if listing_alias is not None and request["ex_date"] >= listing_alias["cutover_date"]:
            raise ContractError("issuer legacy code alias is outside its verified time window")
        accepted_codes = {code}
        if alias is not None:
            accepted_codes.add(alias["old_code"])
        if listing_alias is not None:
            accepted_codes.add(listing_alias["old_code"][:6])
        candidates: dict[str, dict[str, str]] = {}
        for day in request["implementation_dates"]:
            if terms_by_day.get(day) != set(TERMS):
                raise ContractError("issuer notice query day or term is missing")
            for item in by_day[day]:
                if not isinstance(item, dict) or item.get("secCode") not in accepted_codes:
                    continue
                title = _normalized_title(item.get("announcementTitle"))
                adjunct = item.get("adjunctUrl")
                notice_id = item.get("announcementId")
                if not isinstance(adjunct, str) or not isinstance(notice_id, str):
                    raise ContractError("issuer notice candidate has malformed identity")
                if (not _DISTRIBUTION_TITLE.search(title) or "实施" not in title
                        or "公告" not in title or _RELATED_ONLY_TITLE.search(title)):
                    continue
                if not adjunct.startswith(f"finalpage/{day}/") or not adjunct.lower().endswith(".pdf"):
                    continue
                candidate = {"announcement_id": notice_id, "title": title,
                             "url": "https://static.cninfo.com.cn/" + adjunct,
                             "implementation_date": day,
                             "matched_sec_code": item["secCode"]}
                if notice_id in candidates and candidates[notice_id] != candidate:
                    raise ContractError("issuer notice ID has conflicting candidates")
                candidates[notice_id] = candidate
        ordered = sorted(candidates.values(), key=lambda item: (item["implementation_date"], item["announcement_id"]))
        paired_key = ((f"{alias['old_code']}.XBSE", request["ex_date"]) if alias else
                      (listing_alias["old_code"], request["ex_date"])
                      if listing_alias else None)
        paired_source = source_by_key.get(paired_key) if paired_key is not None else None
        results.append({**request, "status": "single_candidate" if len(ordered) == 1
                        else "multiple_candidates" if ordered else "no_exact_candidate",
                        "candidates": ordered,
                        **({"paired_legacy_source_instrument": paired_key[0],
                            "paired_legacy_source_record_ids": paired_source["source_record_ids"],
                            "paired_legacy_implementation_dates": paired_source["implementation_dates"]}
                           if paired_source is not None else {})})
    return results


def fetch_day(
    day: str, term: str, *, cache: Path, post: Callable[[dict[str, str]], bytes],
    max_pages: int, delay_seconds: float,
) -> list[dict[str, Any]]:
    """Cache complete paginated responses; an incomplete day never looks empty."""
    if term not in TERMS or max_pages < 1 or delay_seconds < 0:
        raise ContractError("issuer notice query parameters are invalid")
    _iso_date(day)
    cache.mkdir(parents=True, exist_ok=True)
    announcements: list[dict[str, Any]] = []
    bindings: list[dict[str, str]] = []
    for number in range(1, max_pages + 1):
        query = {"pageNum": str(number), "pageSize": "30", "column": "szse",
                 "tabName": "fulltext", "plate": "", "stock": "", "searchkey": term,
                 "secid": "", "category": "", "trade": "", "seDate": f"{day}~{day}",
                 "sortName": "", "sortType": "", "isHLtitle": "true"}
        query_identity = hashlib.sha256(json.dumps(
            {"url": QUERY_URL, "query": query}, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
        path = cache / f"{day}-{TERMS.index(term)}-page{number}-{query_identity[:16]}.json"
        cached = path.exists()
        if cached:
            raw = path.read_bytes()
        else:
            raw = post(query)
            if not isinstance(raw, bytes):
                raise ContractError("issuer notice response is not bytes")
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ContractError("cached issuer notice response is invalid JSON") from exc
        if not isinstance(payload, dict):
            raise ContractError("issuer notice response has an invalid page shape")
        entries = payload.get("announcements")
        if entries is None and payload.get("totalAnnouncement") == 0 and payload.get("hasMore") is False:
            entries = []
        if not isinstance(entries, list) or not isinstance(payload.get("hasMore"), bool):
            raise ContractError("issuer notice response has an invalid page shape")
        announcements.extend(entries)
        if not payload["hasMore"]:
            total = payload.get("totalAnnouncement")
            if type(total) is not int or total != len(announcements):
                raise ContractError("issuer notice pagination count is inconsistent")
        if not cached:
            with path.open("xb") as target:
                target.write(raw)
            time.sleep(delay_seconds)
        bindings.append({"file": path.name, "query_sha256": query_identity,
                         "response_sha256": hashlib.sha256(raw).hexdigest()})
        if not payload["hasMore"]:
            return [{"day": day, "term": term, "complete": True,
                     "announcements": announcements, "cache_bindings": bindings}]
    raise ContractError("issuer notice pagination exceeds configured page cap")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-audit", type=Path, required=True)
    parser.add_argument("--source-audit-sha256", required=True)
    parser.add_argument("--ex-start", required=True)
    parser.add_argument("--ex-end", required=True)
    parser.add_argument("--out-root", type=Path, required=True)
    parser.add_argument("--out", type=Path,
                        help="new diagnostic report path; existing reports are never overwritten")
    parser.add_argument("--max-pages", type=int, default=100)
    parser.add_argument("--delay-seconds", type=float, default=0.3)
    parser.add_argument("--bse-mapping-source", type=Path)
    parser.add_argument("--bse-mapping-sha256")
    parser.add_argument("--listing-lineage-report", type=Path, action="append", default=[])
    parser.add_argument("--listing-lineage-sha256", action="append", default=[])
    args = parser.parse_args(argv)
    if (args.bse_mapping_source is None) != (args.bse_mapping_sha256 is None):
        parser.error("BSE mapping source and checksum must be supplied together")
    if args.bse_mapping_source is not None and args.ex_end >= "2025-05-06":
        raise ContractError("BSE legacy aliases require a pre-pilot ex-date window")
    if len(args.listing_lineage_report) != len(args.listing_lineage_sha256):
        parser.error("listing lineage reports and checksums must be supplied together")
    bse_aliases = (load_bse_aliases(args.bse_mapping_source, args.bse_mapping_sha256)
                   if args.bse_mapping_source is not None else None)
    listing_bindings = list(zip(args.listing_lineage_report, args.listing_lineage_sha256))
    listing_aliases = load_listing_lineage_aliases(listing_bindings)
    source_bytes = args.source_audit.read_bytes()
    source_sha = hashlib.sha256(source_bytes).hexdigest()
    if source_sha != args.source_audit_sha256:
        raise ContractError("issuer notice source audit checksum mismatch")
    requests = source_requests(json.loads(source_bytes), ex_start=args.ex_start, ex_end=args.ex_end)
    days = sorted({day for request in requests for day in request["implementation_dates"]})
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    headers = {"User-Agent": "Mozilla/5.0", "Referer": LANDING_URL}
    opener.open(urllib.request.Request(LANDING_URL, headers=headers), timeout=20).read()

    def post(query: dict[str, str]) -> bytes:
        encoded = urllib.parse.urlencode(query).encode("utf-8")
        request = urllib.request.Request(QUERY_URL, data=encoded, headers=headers)
        with opener.open(request, timeout=30) as response:
            if response.status != 200:
                raise ContractError("issuer notice query HTTP status is not 200")
            return response.read()

    pages: list[dict[str, Any]] = []
    for day in days:
        for term in TERMS:
            pages.extend(fetch_day(day, term, cache=args.out_root / "query",
                                   post=post, max_pages=args.max_pages,
                                   delay_seconds=args.delay_seconds))
        print(json.dumps({"implementation_date": day, "status": "query_complete"}), flush=True)
    results = candidate_report(requests, pages, bse_aliases=bse_aliases,
                               listing_aliases=listing_aliases)
    report = {"record_version": 1, "kind": "issuer_notice_discovery_diagnostic",
              "source_audit_sha256": source_sha, "ex_window": [args.ex_start, args.ex_end],
              "query_url": QUERY_URL, "query_terms": list(TERMS),
              "query_profile": {"page_size": 30, "column": "szse", "tab_name": "fulltext",
                                "stock": "", "date_policy": "exact_source_implementation_day"},
              "query_page_bindings": [binding for page in pages
                                      for binding in page["cache_bindings"]],
              **({"bse_mapping_source_sha256": args.bse_mapping_sha256,
                  "bse_alias_policy": "pre_2025_05_06_with_paired_source_warning"}
                 if bse_aliases is not None else {}),
              **({"listing_lineage_bindings": [
                  {"source_sha256": alias["source_sha256"], "old_code": alias["old_code"],
                   "new_code": new, "cutover_date": alias["cutover_date"]}
                  for new, alias in sorted(listing_aliases.items())],
                  "listing_alias_policy": "pre_cutover_with_paired_source_warning"}
                 if listing_aliases else {}),
              "source_key_count": len(requests), "implementation_day_count": len(days),
              "results": results, "historical_supplier_vintage_verified": False,
              "issuer_economic_approval": False}
    args.out_root.mkdir(parents=True, exist_ok=True)
    out = args.out or args.out_root / f"issuer-notice-discovery-{args.ex_start}-{args.ex_end}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8") as target:
        json.dump(report, target, ensure_ascii=False, sort_keys=True, indent=2)
        target.write("\n")
    print(json.dumps({"report": str(out), "sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
                      "statuses": {status: sum(row["status"] == status for row in results)
                                   for status in sorted({row["status"] for row in results})}},
                     ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
