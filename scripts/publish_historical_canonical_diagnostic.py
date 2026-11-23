#!/usr/bin/env python3
"""Publish retrospective Tushare daily snapshots as diagnostic canonical-v2 bars.

The annual source audit establishes raw coverage, not historical availability.
Every output carries that limitation and uses a mechanical quality report only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from uq.adapters.tushare import TushareAdapter, _to_instrument
from uq.contracts.artifacts import QualityReportStore
from uq.contracts.canonical_v2 import CanonicalV2Store, file_sha256_bytes, read_canonical_v2
from uq.contracts.gate_contracts import sha256_json
from uq.contracts.schema import load_schema
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError


_ENDPOINTS = ("daily", "adj_factor", "stk_limit", "suspend_d")
_REQUIRED = {
    "daily": {"ts_code", "trade_date", "open", "high", "low", "close", "vol", "amount"},
    "adj_factor": {"ts_code", "trade_date", "adj_factor"},
    "stk_limit": {"ts_code", "trade_date", "up_limit", "down_limit"},
    "suspend_d": {"ts_code", "trade_date", "suspend_type"},
}


def _read_json(path: Path, *, expected_sha256: str | None = None) -> dict[str, Any]:
    raw = path.read_bytes()
    if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ContractError(f"source report checksum changed: {path}")
    document = json.loads(raw)
    if not isinstance(document, dict):
        raise ContractError(f"source report is not an object: {path}")
    return document


def _reports(audit: dict[str, Any], days: list[str]) -> dict[str, dict[str, dict[str, Any]]]:
    by_endpoint: dict[str, dict[str, dict[str, Any]]] = {}
    for endpoint in _ENDPOINTS:
        binding = audit["fetch_report_bindings"][endpoint]
        report = _read_json(Path(binding["path"]), expected_sha256=binding["sha256"])
        rows = report.get("results")
        if (report.get("kind") != "tushare_dependency_fetch"
                or report.get("endpoint") != endpoint
                or report.get("status") not in {"published", "already_present"}
                or not isinstance(rows, list) or len(rows) != len(days)):
            raise ContractError(f"{endpoint} annual fetch report is incomplete")
        dates = [row.get("query", {}).get("trade_date") for row in rows]
        if dates != [day.replace("-", "") for day in days]:
            raise ContractError(f"{endpoint} fetch report does not cover audit calendar")
        by_endpoint[endpoint] = dict(zip(days, rows))
    return by_endpoint


def _snapshot(
    store: TushareDependencyStore, endpoint: str, row: dict[str, Any], day: str,
) -> tuple[dict[str, Any], pd.DataFrame]:
    manifest, frame = store.read_frame(row["generation_id"], dataset=endpoint)
    if (manifest["query"] != row["query"]
            or manifest["row_count"] != row["row_count"]
            or manifest["data_artifact"]["checksum_sha256"] != row["data_checksum_sha256"]):
        raise ContractError(f"{endpoint} snapshot does not match fetch report on {day}")
    if not _REQUIRED[endpoint] <= set(frame):
        raise ContractError(f"{endpoint} snapshot is missing fields on {day}")
    if not frame.empty and set(frame["trade_date"].astype(str)) != {day.replace("-", "")}:
        raise ContractError(f"{endpoint} snapshot has an off-date row on {day}")
    if frame["ts_code"].duplicated().any():
        raise ContractError(f"{endpoint} snapshot has duplicate codes on {day}")
    if endpoint != "suspend_d" and frame.empty:
        raise ContractError(f"{endpoint} snapshot is empty on {day}")
    return manifest, frame


def _mapped(frame: pd.DataFrame, column: str) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=["instrument", "session_date", column])
    return pd.DataFrame({
        "instrument": frame["ts_code"].map(_to_instrument),
        "session_date": pd.to_datetime(frame["trade_date"], format="%Y%m%d"),
        column: pd.to_numeric(frame[column], errors="raise"),
    })


def _normalized_day(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    factors = _mapped(frames["adj_factor"], "adj_factor")
    limits = frames["stk_limit"]
    price_bands = pd.DataFrame({
        "instrument": limits["ts_code"].map(_to_instrument),
        "session_date": pd.to_datetime(limits["trade_date"], format="%Y%m%d"),
        "limit_up": pd.to_numeric(limits["up_limit"], errors="raise"),
        "limit_down": pd.to_numeric(limits["down_limit"], errors="raise"),
    })
    for column in ("limit_up", "limit_down"):
        price_bands.loc[
            (price_bands[column] <= 0) | (price_bands[column] >= 99999), column
        ] = float("nan")
    suspended = {
        (_to_instrument(row.ts_code), date.fromisoformat(str(row.trade_date)))
        for row in frames["suspend_d"].itertuples(index=False)
        if str(row.suspend_type) == "S"
    }
    if len(suspended) != len(frames["suspend_d"]):
        raise ContractError("suspend_d contains a non-suspension row")
    return TushareAdapter._normalize_v2(frames["daily"], factors, price_bands, suspended)


def _day(
    store: TushareDependencyStore, rows: dict[str, dict[str, dict[str, Any]]],
    day: str, schema: Any,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    frames: dict[str, pd.DataFrame] = {}
    raw_artifacts: dict[str, Any] = {}
    for endpoint in _ENDPOINTS:
        manifest, frame = _snapshot(store, endpoint, rows[endpoint][day], day)
        frames[endpoint] = frame
        raw_artifacts[endpoint] = {
            "generation_id": manifest["generation_id"],
            "data_checksum_sha256": manifest["data_artifact"]["checksum_sha256"],
        }
    result = _normalized_day(frames)
    schema.validate(result)
    if len(result) != len(frames["daily"]):
        raise ContractError(f"canonical row count differs from raw daily on {day}")
    return result, raw_artifacts


def publish_year(*, source_root: Path, audit_path: Path, output_root: Path, preflight_only: bool) -> dict[str, Any]:
    audit_raw = audit_path.read_bytes()
    audit = _read_json(audit_path)
    if (audit.get("kind") != "tushare_factor_source_coverage_audit"
            or audit.get("record_version") != 6
            or audit.get("historical_vintage_verified") is not False
            or audit.get("strict_pit_eligible") is not False
            or sha256_json({k: v for k, v in audit.items() if k != "generation_id"})
            != audit.get("generation_id")
            or Path(audit.get("source_root", "")).resolve() != source_root.resolve()):
        raise ContractError("annual v6 audit identity or diagnostic boundary mismatches")
    days = [entry["session_date"] for entry in audit["daily_coverage"]]
    if (len(days) != audit.get("session_count") or days != sorted(set(days))
            or any(date.fromisoformat(day).year != audit["year"] for day in days)):
        raise ContractError("annual audit session set is invalid")
    rows = _reports(audit, days)
    source = TushareDependencyStore(source_root)
    schema = load_schema("config/schemas/bars_daily.v2.yaml")
    code_fingerprint = sha256_json({
        "publisher": file_sha256_bytes(Path(__file__).read_bytes()),
        "adapter": file_sha256_bytes((Path(__file__).resolve().parents[1] / "src/uq/adapters/tushare.py").read_bytes()),
    })
    canonical = CanonicalV2Store(output_root, code_fingerprint=code_fingerprint)

    # Fail before the first immutable output if any session has a malformed or
    # incomplete raw source. A later crash may leave a resumable prefix only.
    for day in days:
        _day(source, rows, day, schema)
    summary: dict[str, Any] = {
        "kind": "historical_canonical_v2_diagnostic",
        "year": audit["year"],
        "source_audit_generation_id": audit["generation_id"],
        "source_audit_sha256": hashlib.sha256(audit_raw).hexdigest(),
        "code_fingerprint": code_fingerprint,
        "session_count": len(days),
        "diagnostic_only": True,
        "historical_vintage_verified": False,
        "strict_pit_eligible": False,
        "partitions": [],
    }
    if preflight_only:
        return summary

    for day in days:
        session = date.fromisoformat(day)
        frame, raw_artifacts = _day(source, rows, day, schema)
        lineage = {
            "source": "tushare_retrospective_raw",
            "source_audit_generation_id": audit["generation_id"],
            "source_audit_sha256": summary["source_audit_sha256"],
            "historical_vintage_verified": False,
            "strict_pit_eligible": False,
        }
        versions = {endpoint: "tushare_dependency_snapshot.v1" for endpoint in _ENDPOINTS}
        generation = canonical.prepare_generation(
            schema, session, frame, lineage, versions, raw_artifacts=raw_artifacts
        )
        report = {
            "report_version": 1, "binding_type": "canonical_v2",
            "bound_generation_id": generation, "policy": "reject_all", "status": "passed",
            "checks": [
                {"name": "duplicate_keys", "threshold": 0, "observed": 0,
                 "level": "error", "result": "passed"},
                {"name": "missing_dependency", "threshold": 0, "observed": 0,
                 "level": "error", "result": "passed"},
                {"name": "coverage", "threshold": 1, "observed": len(frame),
                 "level": "error", "result": "passed"},
            ],
            "errors": [],
            "warnings": ["diagnostic mechanical checks only; historical PIT and independent quality are unverified"],
        }
        reports = QualityReportStore()
        try:
            directory = reports.save(output_root, report)
        except ContractError:
            existing = reports.read(output_root, generation, binding_type="canonical_v2")
            if existing != report:
                raise
            directory = output_root / "reports" / "canonical_v2" / generation
        quality_checksum = file_sha256_bytes((directory / "report.json").read_bytes())
        partition = output_root / "canonical" / schema.dataset / schema.version / f"date={day}"
        if partition.exists():
            manifest = _read_json(partition / "manifest.json")
            prior = read_canonical_v2(
                output_root, schema, session, expected_anchor=manifest["trust_anchor_sha256"]
            )
            if (not prior.equals(frame.sort_values(list(schema.sort_key)).reset_index(drop=True))
                    or manifest["lineage"] != lineage or manifest["raw_artifacts"] != raw_artifacts
                    or manifest["code_fingerprint"] != code_fingerprint):
                raise ContractError(f"existing diagnostic canonical partition differs on {day}")
        else:
            canonical.publish(
                schema, session, frame, lineage, versions,
                quality_checksum=quality_checksum, raw_artifacts=raw_artifacts,
            )
            manifest = _read_json(partition / "manifest.json")
            read_canonical_v2(
                output_root, schema, session, expected_anchor=manifest["trust_anchor_sha256"]
            )
        summary["partitions"].append({
            "session_date": day, "row_count": len(frame),
            "generation_id": manifest["generation_id"],
            "null_adj_factor": int(frame["adj_factor"].isna().sum()),
            "null_limit_up": int(frame["limit_up"].isna().sum()),
            "null_limit_down": int(frame["limit_down"].isna().sum()),
        })
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--source-audit-report", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--summary-output", type=Path)
    args = parser.parse_args()
    result = publish_year(
        source_root=args.source_root,
        audit_path=args.source_audit_report,
        output_root=args.output_root,
        preflight_only=args.preflight_only,
    )
    content = json.dumps(result, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    if args.summary_output:
        args.summary_output.parent.mkdir(parents=True, exist_ok=True)
        if args.summary_output.exists() and args.summary_output.read_text(encoding="utf-8") != content:
            raise ContractError("existing diagnostic summary differs")
        args.summary_output.write_text(content, encoding="utf-8")
    else:
        print(content)


if __name__ == "__main__":
    main()
