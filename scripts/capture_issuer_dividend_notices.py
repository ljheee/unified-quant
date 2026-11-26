#!/usr/bin/env python3
"""Cache issuer PDF candidates discovered from complete CNINFO query pages.

This is retrospective source acquisition. A PDF byte checksum does not approve
the issuer's distribution terms or certify historical market-time visibility.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

from uq.errors import ContractError


_NOTICE_PATH = re.compile(r"/finalpage/[0-9]{4}-[0-9]{2}-[0-9]{2}/[A-Za-z0-9_-]+\.PDF", re.I)


def cache_pdf(candidate: dict, *, directory: Path, fetch: Callable[[str], bytes]) -> dict:
    """Capture one exact-host PDF atomically and refuse corrupt existing bytes."""
    url = candidate.get("url")
    instrument = candidate.get("instrument")
    ex_date = candidate.get("ex_date")
    notice_id = candidate.get("announcement_id")
    if not all(isinstance(value, str) for value in (url, instrument, ex_date, notice_id)):
        raise ContractError("issuer PDF candidate identity is malformed")
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != "static.cninfo.com.cn"
            or _NOTICE_PATH.fullmatch(parts.path) is None or parts.query or parts.fragment
            or re.fullmatch(r"[0-9]{6}\.(?:XSHG|XSHE|XBSE)", instrument) is None
            or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", ex_date) is None
            or re.fullmatch(r"[0-9]+", notice_id) is None):
        raise ContractError("issuer PDF candidate has an unsafe or unexpected identity")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{instrument}-{ex_date}-{notice_id}.pdf"
    if path.is_symlink():
        raise ContractError("issuer PDF cache path is a symlink")
    if path.exists():
        raw = path.read_bytes()
        if not raw.startswith(b"%PDF-") or len(raw) < 100:
            raise ContractError("existing issuer PDF cache is invalid")
        disposition = "existing"
    else:
        raw = fetch(url)
        if not isinstance(raw, bytes) or not raw.startswith(b"%PDF-") or len(raw) < 100:
            raise ContractError("issuer PDF response is not a complete PDF candidate")
        staging = directory / f".staging-{uuid.uuid4().hex}"
        try:
            with staging.open("xb") as target:
                target.write(raw)
                target.flush()
                os.fsync(target.fileno())
            try:
                os.link(staging, path)
            except FileExistsError as exc:
                if path.is_symlink() or path.read_bytes() != raw:
                    raise ContractError("concurrent issuer PDF cache identity conflict") from exc
        finally:
            staging.unlink(missing_ok=True)
        disposition = "new"
    return {"file": path.name, "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw), "disposition": disposition}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--discovery-report", type=Path, required=True)
    parser.add_argument("--discovery-sha256", required=True)
    parser.add_argument("--out-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-new", type=int, default=100)
    parser.add_argument("--delay-seconds", type=float, default=0.3)
    args = parser.parse_args(argv)
    if args.max_new < 1 or args.delay_seconds < 0:
        parser.error("max-new must be positive and delay-seconds nonnegative")
    report_bytes = args.discovery_report.read_bytes()
    report_sha = hashlib.sha256(report_bytes).hexdigest()
    if report_sha != args.discovery_sha256:
        raise ContractError("issuer PDF discovery report checksum mismatch")
    discovery = json.loads(report_bytes)
    if (discovery.get("kind") != "issuer_notice_discovery_diagnostic"
            or discovery.get("historical_supplier_vintage_verified") is not False
            or discovery.get("issuer_economic_approval") is not False):
        raise ContractError("issuer PDF discovery report has an invalid scope")
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.cninfo.com.cn/"}

    def fetch(url: str) -> bytes:
        request = urllib.request.Request(url, headers=headers)
        with opener.open(request, timeout=30) as response:
            if response.status != 200:
                raise ContractError("issuer PDF HTTP status is not 200")
            return response.read()

    results = []
    new_count = 0
    for row in discovery["results"]:
        identity = {"instrument": row["instrument"], "ex_date": row["ex_date"],
                    "source_record_ids": row["source_record_ids"]}
        if row["status"] != "single_candidate" or len(row["candidates"]) != 1:
            results.append({**identity, "status": "not_single_candidate"})
            continue
        candidate = {**row["candidates"][0], "instrument": row["instrument"],
                     "ex_date": row["ex_date"]}
        cache_path = args.out_root / "pdf" / (
            f"{candidate['instrument']}-{candidate['ex_date']}-{candidate['announcement_id']}.pdf")
        if new_count >= args.max_new and not cache_path.exists():
            results.append({**identity, "status": "deferred_limit"})
            continue
        captured = cache_pdf(candidate, directory=args.out_root / "pdf", fetch=fetch)
        if captured["disposition"] == "new":
            new_count += 1
            time.sleep(args.delay_seconds)
        results.append({**identity, "status": "captured", "candidate": row["candidates"][0],
                        "pdf": captured})
    report = {"record_version": 1, "kind": "issuer_notice_pdf_capture_diagnostic",
              "discovery_report_sha256": report_sha, "new_pdf_count": new_count,
              "captured_pdf_count": sum(row["status"] == "captured" for row in results),
              "source_key_count": len(results), "results": results,
              "historical_supplier_vintage_verified": False,
              "issuer_economic_approval": False}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as target:
        json.dump(report, target, ensure_ascii=False, sort_keys=True, indent=2)
        target.write("\n")
    print(json.dumps({"out": str(args.out), "sha256": hashlib.sha256(args.out.read_bytes()).hexdigest(),
                      "new_pdf_count": new_count, "captured_pdf_count": report["captured_pdf_count"]},
                     ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
