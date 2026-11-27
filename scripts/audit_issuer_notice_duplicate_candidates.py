#!/usr/bin/env python3
"""Check whether two issuer-index candidates are the same PDF bytes."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from uq.errors import ContractError


_SHA = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"[0-9]{6}\.XBSE")


def _read_pinned(path: Path, digest: str) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ContractError("duplicate-candidate input unavailable") from exc
    if _SHA.fullmatch(digest) is None or hashlib.sha256(raw).hexdigest() != digest:
        raise ContractError("duplicate-candidate input checksum mismatch")
    try:
        value = json.loads(raw)
    except (UnicodeError, ValueError) as exc:
        raise ContractError("duplicate-candidate input invalid JSON") from exc
    if not isinstance(value, dict):
        raise ContractError("duplicate-candidate input must be an object")
    return value


def _pdf_text(path: Path) -> str:
    try:
        return subprocess.check_output(["pdftotext", "-layout", str(path), "-"],
                                       text=True, stderr=subprocess.PIPE, timeout=30)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ContractError("duplicate-candidate PDF text unavailable") from exc


def audit_duplicate_candidates(
    source: dict[str, Any], discovery: dict[str, Any], manifest: dict[str, Any],
    *, source_sha256: str, pdf_root: Path,
    text_reader: Callable[[Path], str] = _pdf_text,
) -> dict[str, Any]:
    if (source.get("status") != "retrospective_source_diagnostic"
            or discovery.get("kind") != "issuer_notice_discovery_diagnostic"
            or discovery.get("source_audit_sha256") != source_sha256
            or manifest.get("kind") != "issuer_notice_duplicate_candidate_input"
            or manifest.get("record_version") != 1
            or not isinstance(source.get("events"), list)
            or not isinstance(discovery.get("results"), list)
            or not isinstance(manifest.get("entries"), list)
            or not manifest["entries"]):
        raise ContractError("duplicate-candidate lineage invalid")
    if any(not isinstance(r, dict) or not isinstance(r.get("instrument"), str)
           or not isinstance(r.get("ex_date"), str)
           for r in source["events"] + discovery["results"]):
        raise ContractError("duplicate-candidate source row malformed")
    source_by_key = {(r["instrument"], r["ex_date"]): r for r in source["events"]}
    found_by_key = {(r["instrument"], r["ex_date"]): r for r in discovery["results"]}
    if (len(source_by_key) != len(source["events"])
            or len(found_by_key) != len(discovery["results"])):
        raise ContractError("duplicate-candidate source keys duplicated")
    checked: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in manifest["entries"]:
        if not isinstance(entry, dict):
            raise ContractError("duplicate-candidate entry malformed")
        instrument, ex_date = entry.get("instrument"), entry.get("ex_date")
        if not isinstance(instrument, str) or _CODE.fullmatch(instrument) is None or not isinstance(ex_date, str):
            raise ContractError("duplicate-candidate key invalid")
        key = (instrument, ex_date)
        if key in seen:
            raise ContractError("duplicate-candidate key repeated")
        seen.add(key)
        source_row, found = source_by_key.get(key), found_by_key.get(key)
        if (not isinstance(source_row, dict) or not isinstance(found, dict)
                or source_row.get("status") != "selected"
                or entry.get("record_id") != source_row.get("record_id")
                or found.get("status") != "multiple_candidates"
                or found.get("source_record_ids") != [entry.get("record_id")]
                or found.get("implementation_dates") != [source_row.get("implementation_announcement_date")]
                or not isinstance(found.get("paired_legacy_source_instrument"), str)):
            raise ContractError("duplicate-candidate key not bound to source and alias")
        old_code = found["paired_legacy_source_instrument"][:6]
        specs, candidates = entry.get("pdfs"), found.get("candidates")
        if (not isinstance(specs, list) or len(specs) != 2
                or not isinstance(candidates, list) or len(candidates) != 2):
            raise ContractError("duplicate-candidate pair must have two files")
        candidate_by_id = {c.get("announcement_id"): c for c in candidates if isinstance(c, dict)}
        if len(candidate_by_id) != 2:
            raise ContractError("duplicate-candidate index IDs invalid")
        seen_ids: set[str] = set()
        bytes_by_id: dict[str, bytes] = {}
        bindings: list[dict[str, str]] = []
        for spec in specs:
            if not isinstance(spec, dict):
                raise ContractError("duplicate-candidate PDF binding malformed")
            ident, file_name, digest = spec.get("announcement_id"), spec.get("file"), spec.get("sha256")
            if (not isinstance(ident, str) or ident not in candidate_by_id or ident in seen_ids
                    or not isinstance(file_name, str) or Path(file_name).name != file_name
                    or not file_name.endswith(".pdf") or not isinstance(digest, str)
                    or _SHA.fullmatch(digest) is None):
                raise ContractError("duplicate-candidate PDF binding invalid")
            seen_ids.add(ident)
            candidate = candidate_by_id[ident]
            url = candidate.get("url")
            if (candidate.get("matched_sec_code") != old_code
                    or candidate.get("implementation_date") != source_row.get("implementation_announcement_date")
                    or not isinstance(url, str) or urlparse(url).hostname != "static.cninfo.com.cn"
                    or not url.endswith(f"/{ident}.PDF")):
                raise ContractError("duplicate-candidate index identity invalid")
            path = pdf_root / file_name
            if path.is_symlink() or not path.is_file():
                raise ContractError("duplicate-candidate PDF unavailable")
            try:
                raw = path.read_bytes()
            except OSError as exc:
                raise ContractError("duplicate-candidate PDF unreadable") from exc
            if not raw.startswith(b"%PDF-") or hashlib.sha256(raw).hexdigest() != digest:
                raise ContractError("duplicate-candidate PDF checksum mismatch")
            if old_code not in re.sub(r"\s+", "", text_reader(path)):
                raise ContractError("duplicate-candidate issuer code absent from PDF")
            bytes_by_id[ident] = raw
            bindings.append({"announcement_id": ident, "url": url, "sha256": digest})
        if len(set(bytes_by_id.values())) != 1:
            raise ContractError("duplicate-candidate PDF bytes differ")
        checked.append({"instrument": instrument, "ex_date": ex_date,
                        "record_id": entry["record_id"],
                        "paired_legacy_source_instrument": found["paired_legacy_source_instrument"],
                        "matched_notice_code": old_code,
                        "pdf_sha256": bindings[0]["sha256"], "pdf_size": len(next(iter(bytes_by_id.values()))),
                        "candidates": sorted(bindings, key=lambda c: c["announcement_id"])})
    return {"kind": "issuer_notice_duplicate_candidate_diagnostic", "record_version": 1,
            "source_audit_sha256": source_sha256, "economic_approval": False,
            "historical_supplier_vintage_verified": False,
            "checked_count": len(checked), "checked": checked}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source-audit", "discovery-report", "manifest"):
        parser.add_argument(f"--{name}", required=True, type=Path)
        parser.add_argument(f"--{name}-sha256", required=True)
    parser.add_argument("--pdf-root", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    source = _read_pinned(args.source_audit, args.source_audit_sha256)
    discovery = _read_pinned(args.discovery_report, args.discovery_report_sha256)
    manifest = _read_pinned(args.manifest, args.manifest_sha256)
    report = audit_duplicate_candidates(source, discovery, manifest,
                                        source_sha256=args.source_audit_sha256, pdf_root=args.pdf_root)
    report["discovery_report_sha256"] = args.discovery_report_sha256
    report["manifest_sha256"] = args.manifest_sha256
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.out.exists():
        raise ContractError("duplicate-candidate report already exists")
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
