#!/usr/bin/env python3
"""Cross-check a pinned BSE code map against the exchange's cached table.

The comparison audits code and listing-date identity and triages unmatched
retrospective dividend source keys. It does not approve economic events or
infer that a code absent from the table was never exchange-listed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from uq.errors import ContractError

if __package__:
    from .discover_issuer_dividend_notices import load_bse_aliases
else:
    from discover_issuer_dividend_notices import load_bse_aliases


OFFICIAL_URL = "https://www.bse.cn/service/code_mapping.html"
_SHA = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"[0-9]{6}")


class _TableRows(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._cell is not None and self._row is not None:
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None


def _read_pinned(path: Path, expected_sha256: str) -> bytes:
    if _SHA.fullmatch(expected_sha256) is None:
        raise ContractError("BSE official comparison checksum is malformed")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ContractError("BSE official comparison input is unreadable") from exc
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ContractError("BSE official comparison checksum mismatch")
    return raw


def _json_object(raw: bytes) -> dict[str, Any]:
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ContractError("BSE official comparison input is invalid JSON") from exc
    if not isinstance(document, dict):
        raise ContractError("BSE official comparison input must be an object")
    return document


def official_rows(raw: bytes) -> dict[str, dict[str, str]]:
    """Read one complete old/new code table, without treating its note as data."""
    try:
        parser = _TableRows()
        parser.feed(raw.decode("utf-8"))
        parser.close()
    except UnicodeDecodeError as exc:
        raise ContractError("BSE official table is not UTF-8") from exc
    header = ["序号", "证券简称", "上市日期", "旧代码", "新代码"]
    positions = [index for index, row in enumerate(parser.rows) if row == header]
    if len(positions) != 1:
        raise ContractError("BSE official table header is missing or duplicated")
    rows: dict[str, dict[str, str]] = {}
    for row in parser.rows[positions[0] + 1:]:
        if len(row) != 5 or not row[0].isdigit():
            break
        ordinal, name, listed_text, old, new = row
        if (int(ordinal) != len(rows) + 1 or _CODE.fullmatch(old) is None
                or re.fullmatch(r"920[0-9]{3}", new) is None
                or old in rows or not name):
            raise ContractError("BSE official table row is malformed")
        try:
            year, month, day = map(int, listed_text.split("/"))
            listed = date(year, month, day).isoformat()
        except (TypeError, ValueError) as exc:
            raise ContractError("BSE official listing date is malformed") from exc
        rows[old] = {"new_code": new, "list_date": listed, "name": name}
    if not rows:
        raise ContractError("BSE official table has no data rows")
    return rows


def compare_mapping(
    official: dict[str, dict[str, str]], mapping: dict[str, Any],
    discovery: dict[str, Any], pair_report: dict[str, Any],
    *, mapping_sha256: str, discovery_sha256: str,
) -> dict[str, Any]:
    if (mapping.get("kind") != "bse_code_mapping_source_diagnostic"
            or not isinstance(mapping.get("rows"), list)
            or discovery.get("kind") != "issuer_notice_discovery_diagnostic"
            or discovery.get("bse_mapping_source_sha256") != mapping_sha256
            or not isinstance(discovery.get("results"), list)
            or pair_report.get("kind") != "bse_alias_dividend_pair_diagnostic"
            or pair_report.get("discovery_report_sha256") != discovery_sha256
            or pair_report.get("mapping_source_sha256") != mapping_sha256
            or not isinstance(pair_report.get("pairs"), list)
            or pair_report.get("pair_count") != len(pair_report["pairs"])):
        raise ContractError("BSE official comparison input bindings disagree")
    mapped: dict[str, dict[str, str]] = {}
    for row in mapping["rows"]:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise ContractError("BSE mapping name is malformed")
        old, new, listed = row.get("o_code"), row.get("n_code"), row.get("list_date")
        if not isinstance(old, str) or not isinstance(new, str) or not isinstance(listed, str):
            raise ContractError("BSE mapping row is malformed")
        mapped[old[:6]] = {"new_code": new[:6],
                           "list_date": f"{listed[:4]}-{listed[4:6]}-{listed[6:]}",
                           "name": row["name"]}
    if set(mapped) != set(official) or any(
        (mapped[old]["new_code"], mapped[old]["list_date"])
        != (row["new_code"], row["list_date"])
        for old, row in official.items()
    ):
        raise ContractError("BSE source and official code/listing-date tables disagree")
    name_differences = [
        {"old_code": old, "new_code": row["new_code"],
         "official_name": row["name"], "tushare_name": mapped[old]["name"]}
        for old, row in sorted(official.items()) if row["name"] != mapped[old]["name"]
    ]
    paired_old: set[tuple[str, str]] = set()
    for pair in pair_report["pairs"]:
        if (not isinstance(pair, dict) or not isinstance(pair.get("legacy_instrument"), str)
                or not isinstance(pair.get("ex_date"), str)):
            raise ContractError("BSE pair report row is malformed")
        key = (pair["legacy_instrument"], pair["ex_date"])
        if key in paired_old:
            raise ContractError("BSE pair report repeats an old source key")
        paired_old.add(key)
    unpaired = []
    for row in discovery["results"]:
        if not isinstance(row, dict):
            raise ContractError("BSE discovery row is malformed")
        instrument = row.get("instrument")
        if (row.get("status") != "no_exact_candidate"
                or not isinstance(instrument, str) or not instrument.endswith(".XBSE")
                or (instrument, row.get("ex_date")) in paired_old):
            continue
        ex_date = row.get("ex_date")
        if not isinstance(ex_date, str):
            raise ContractError("BSE discovery ex-date is malformed")
        code = instrument[:6]
        official_row = official.get(code)
        if code.startswith("920"):
            category = "normalized_code_unmatched"
        elif official_row is None:
            category = "absent_from_official_mapping"
        elif official_row["list_date"] > ex_date:
            category = "official_listing_after_ex_date"
        else:
            category = "official_listing_on_or_before_ex_date"
        unpaired.append({"instrument": instrument, "ex_date": ex_date,
                         "source_record_ids": row.get("source_record_ids"),
                         "category": category,
                         "official_new_code": official_row["new_code"] if official_row else None,
                         "official_list_date": official_row["list_date"] if official_row else None})
    unpaired.sort(key=lambda row: (row["instrument"], row["ex_date"]))
    return {"mapping_row_count": len(mapped),
            "code_and_listing_date_match_count": len(mapped),
            "name_difference_count": len(name_differences),
            "name_differences": name_differences,
            "paired_old_source_count": len(paired_old),
            "unpaired_bse_source_count": len(unpaired),
            "unpaired_categories": {
                category: sum(row["category"] == category for row in unpaired)
                for category in ("official_listing_after_ex_date", "absent_from_official_mapping",
                                 "official_listing_on_or_before_ex_date", "normalized_code_unmatched")},
            "unpaired_bse_sources": unpaired}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("official-html", "official-provenance", "mapping-source",
                 "discovery-report", "pair-report"):
        parser.add_argument(f"--{name}", type=Path, required=True)
        parser.add_argument(f"--{name}-sha256", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    html_raw = _read_pinned(args.official_html, args.official_html_sha256)
    provenance = _json_object(_read_pinned(args.official_provenance,
                                           args.official_provenance_sha256))
    if (provenance.get("bse_mapping_url") != OFFICIAL_URL
            or provenance.get("bse_mapping_sha256") != args.official_html_sha256):
        raise ContractError("BSE official page provenance disagrees")
    mapping = _json_object(_read_pinned(args.mapping_source, args.mapping_source_sha256))
    load_bse_aliases(args.mapping_source, args.mapping_source_sha256)
    discovery = _json_object(_read_pinned(args.discovery_report, args.discovery_report_sha256))
    pairs = _json_object(_read_pinned(args.pair_report, args.pair_report_sha256))
    summary = compare_mapping(official_rows(html_raw), mapping, discovery, pairs,
                              mapping_sha256=args.mapping_source_sha256,
                              discovery_sha256=args.discovery_report_sha256)
    output = {"kind": "bse_code_mapping_official_crosscheck_diagnostic", "record_version": 1,
              "official_page_url": OFFICIAL_URL,
              "official_html_sha256": args.official_html_sha256,
              "official_provenance_sha256": args.official_provenance_sha256,
              "mapping_source_sha256": args.mapping_source_sha256,
              "discovery_report_sha256": args.discovery_report_sha256,
              "pair_report_sha256": args.pair_report_sha256,
              **summary, "economic_approval": False,
              "historical_supplier_vintage_verified": False}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as target:
        json.dump(output, target, ensure_ascii=False, sort_keys=True, indent=2)
        target.write("\n")
    print(json.dumps({"out": str(args.out),
                      "sha256": hashlib.sha256(args.out.read_bytes()).hexdigest(),
                      **{key: value for key, value in summary.items()
                         if key in {"mapping_row_count", "code_and_listing_date_match_count",
                                    "name_difference_count", "paired_old_source_count",
                                    "unpaired_bse_source_count", "unpaired_categories"}}},
                     ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
