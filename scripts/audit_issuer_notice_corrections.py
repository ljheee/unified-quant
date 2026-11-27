#!/usr/bin/env python3
"""Bind an original issuer dividend notice to its correction without approval."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from uq.errors import ContractError


_SHA = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"[0-9]{6}\.(?:XSHE|XSHG)")
_ANCHORS = {
    "date_correction": (
        "original_cash_anchor", "original_wrong_record_date_anchor",
        "original_wrong_ex_date_anchor", "corrected_record_date_anchor",
        "corrected_ex_date_anchor", "unchanged_terms_anchor",
    ),
    "reference_price_correction": (
        "original_cash_anchor", "original_reference_anchor",
        "corrected_reference_anchor", "unchanged_terms_anchor",
    ),
}


def _read_pinned(path: Path, expected: str) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ContractError("issuer correction input unavailable") from exc
    if _SHA.fullmatch(expected) is None or hashlib.sha256(raw).hexdigest() != expected:
        raise ContractError("issuer correction input checksum mismatch")
    try:
        value = json.loads(raw)
    except (UnicodeError, ValueError) as exc:
        raise ContractError("issuer correction input invalid JSON") from exc
    if not isinstance(value, dict):
        raise ContractError("issuer correction input must be an object")
    return value


def _pdf_text(path: Path) -> str:
    try:
        return subprocess.check_output(
            ["pdftotext", "-layout", str(path), "-"],
            text=True, stderr=subprocess.PIPE, timeout=30,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ContractError("issuer correction PDF text unavailable") from exc


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", value)


def audit_corrections(
    source: dict[str, Any], discovery: dict[str, Any], manifest: dict[str, Any],
    *, source_sha256: str, pdf_root: Path,
    text_reader: Callable[[Path], str] = _pdf_text,
) -> dict[str, Any]:
    if (source.get("status") != "retrospective_source_diagnostic"
            or discovery.get("kind") != "issuer_notice_discovery_diagnostic"
            or discovery.get("source_audit_sha256") != source_sha256
            or manifest.get("kind") != "issuer_notice_correction_input"
            or manifest.get("record_version") != 1
            or not isinstance(source.get("events"), list)
            or not isinstance(discovery.get("results"), list)
            or not isinstance(manifest.get("entries"), list)
            or not manifest["entries"]):
        raise ContractError("issuer correction lineage invalid")
    source_by_key = {(r.get("instrument"), r.get("ex_date")): r
                     for r in source["events"] if isinstance(r, dict)}
    found_by_key = {(r.get("instrument"), r.get("ex_date")): r
                    for r in discovery["results"] if isinstance(r, dict)}
    if (len(source_by_key) != len(source["events"])
            or len(found_by_key) != len(discovery["results"])):
        raise ContractError("issuer correction input has duplicate or malformed keys")
    checked: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in manifest["entries"]:
        if not isinstance(entry, dict):
            raise ContractError("issuer correction entry malformed")
        instrument, ex_date = entry.get("instrument"), entry.get("ex_date")
        if not isinstance(instrument, str) or _CODE.fullmatch(instrument) is None or not isinstance(ex_date, str):
            raise ContractError("issuer correction key invalid")
        key = (instrument, ex_date)
        if key in seen:
            raise ContractError("issuer correction key duplicated")
        seen.add(key)
        original, found = source_by_key.get(key), found_by_key.get(key)
        if (not isinstance(original, dict) or not isinstance(found, dict)
                or original.get("status") != "selected"
                or found.get("status") != "multiple_candidates"
                or found.get("source_record_ids") != [entry.get("record_id")]
                or entry.get("record_id") != original.get("record_id")
                or entry.get("record_date") != original.get("record_date")
                or found.get("implementation_dates") != [original.get("implementation_announcement_date")]):
            raise ContractError("issuer correction key is not the pinned multiple-candidate source")
        try:
            gross = Decimal(str(entry["gross_cash_per_share"]))
            source_gross = Decimal(str(original["gross_cash_per_share"]))
        except (KeyError, InvalidOperation, TypeError) as exc:
            raise ContractError("issuer correction gross cash invalid") from exc
        if not gross.is_finite() or gross < 0 or gross != source_gross:
            raise ContractError("issuer correction gross cash differs from source")
        case_type = entry.get("case_type")
        if case_type not in _ANCHORS:
            raise ContractError("issuer correction case type invalid")
        candidates = found.get("candidates")
        if not isinstance(candidates, list) or len(candidates) != 2:
            raise ContractError("issuer correction requires exactly two candidates")
        bindings: dict[str, dict[str, str]] = {}
        texts: dict[str, str] = {}
        used_ids: set[str] = set()
        for role in ("original", "correction"):
            spec = entry.get(role)
            if not isinstance(spec, dict):
                raise ContractError("issuer correction PDF binding missing")
            candidate_id, file_name, digest = spec.get("announcement_id"), spec.get("file"), spec.get("sha256")
            if (not isinstance(candidate_id, str) or not isinstance(file_name, str)
                    or Path(file_name).name != file_name or not file_name.endswith(".pdf")
                    or not isinstance(digest, str) or _SHA.fullmatch(digest) is None):
                raise ContractError("issuer correction PDF binding invalid")
            matched = [c for c in candidates if isinstance(c, dict) and c.get("announcement_id") == candidate_id]
            if len(matched) != 1 or candidate_id in used_ids:
                raise ContractError("issuer correction candidate binding invalid")
            used_ids.add(candidate_id)
            candidate = matched[0]
            if (candidate.get("matched_sec_code") != instrument[:6]
                    or candidate.get("implementation_date") != original.get("implementation_announcement_date")
                    or not isinstance(candidate.get("title"), str)
                    or ("更正" in candidate["title"]) != (role == "correction")):
                raise ContractError("issuer correction candidate identity invalid")
            path = pdf_root / file_name
            if path.is_symlink() or not path.is_file():
                raise ContractError("issuer correction PDF unavailable")
            raw = path.read_bytes()
            if not raw.startswith(b"%PDF-") or hashlib.sha256(raw).hexdigest() != digest:
                raise ContractError("issuer correction PDF checksum mismatch")
            texts[role] = _compact(text_reader(path))
            bindings[role] = {"announcement_id": candidate_id, "url": candidate["url"], "sha256": digest}
        for name in _ANCHORS[case_type]:
            role = "original" if name.startswith("original_") else "correction"
            anchor = entry.get(name)
            if not isinstance(anchor, str) or len(_compact(anchor)) < 8 or _compact(anchor) not in texts[role]:
                raise ContractError(f"issuer correction text anchor missing: {name}")
        checked.append({
            "instrument": instrument, "ex_date": ex_date, "record_id": entry["record_id"],
            "record_date": entry["record_date"], "case_type": case_type,
            "gross_cash_per_share": str(gross), "original": bindings["original"],
            "correction": bindings["correction"],
            "text_anchors_verified": list(_ANCHORS[case_type]),
        })
    return {
        "kind": "issuer_notice_correction_diagnostic", "record_version": 1,
        "source_audit_sha256": source_sha256, "economic_approval": False,
        "historical_supplier_vintage_verified": False,
        "checked_count": len(checked), "checked": checked,
    }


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
    report = audit_corrections(source, discovery, manifest,
                               source_sha256=args.source_audit_sha256, pdf_root=args.pdf_root)
    report["discovery_report_sha256"] = args.discovery_report_sha256
    report["manifest_sha256"] = args.manifest_sha256
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.out.exists():
        raise ContractError("issuer correction report already exists")
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
