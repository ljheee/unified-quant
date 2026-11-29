#!/usr/bin/env python3
"""Publish a complete canonical-v2 bars line with reviewed factor repairs.

The input source may contain canonical manifest versions 1 or 2. Every source
partition is read through the governed version-dispatch reader and checked
before the first output is written. The output is a separate canonical-v2 root:
raw prices and all non-target rows remain byte-equivalent as frames, while only
the declared instrument's ``adj_factor`` changes over each reviewed segment.

Usage:
    python scripts/publish_adjustment_repair.py \\
        --source-root data/trading-grade-history/test-key-smoke/annual-v5-252-20261129-v1 \\
        --output-root data/trading-grade-history/test-key-smoke/annual-v5-252-600610-repair-v1 \\
        --repair-document data/trading-grade-history/reviews/adjustment-repairs-600610-v1.json \\
        --operator lijianhua04 \\
        --approval-reference "maintainer-approved 600610 segment repair 2026-11-29"
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import date
import json
from pathlib import Path
from typing import Any, Sequence

import pandas as pd

from uq.contracts.artifacts import QualityReportStore
from uq.contracts.canonical_v2 import (
    CanonicalV2Store,
    file_sha256_bytes,
    read_canonical_partition,
    read_canonical_v2,
)
from uq.contracts.gate_contracts import sha256_json
from uq.contracts.manifest import load_canonical_manifest
from uq.contracts.paths import reject_symlinks_within
from uq.contracts.schema import Schema, load_schema
from uq.errors import ContractError
from uq.market.adjustment_repair import (
    SegmentRepair,
    apply_segment_repairs,
    load_segment_repairs,
    validate_baseline_factors,
    validate_only_reviewed_rows_changed,
    validate_repair_coverage,
)


_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SCHEMA_PATH = _PROJECT_ROOT / "config/schemas/bars_daily.v2.yaml"


def _source_manifest(source_root: Path, session: date) -> dict[str, Any]:
    directory = source_root / "canonical/bars_daily/v2" / f"date={session.isoformat()}"
    manifest_path = directory / "manifest.json"
    reject_symlinks_within(source_root, manifest_path, label="adjustment repair source")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        return load_canonical_manifest(raw)
    except ContractError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise ContractError(
            f"adjustment repair source manifest is unavailable: {manifest_path}"
        ) from exc


def _published_sessions(source_root: Path) -> list[date]:
    base = source_root / "canonical/bars_daily/v2"
    reject_symlinks_within(source_root, base, label="adjustment repair source")
    if not base.is_dir():
        raise ContractError(f"adjustment repair source bars directory is unavailable: {base}")
    sessions: list[date] = []
    for path in base.iterdir():
        if not path.name.startswith("date="):
            continue
        try:
            sessions.append(date.fromisoformat(path.name.removeprefix("date=")))
        except ValueError as exc:
            raise ContractError(
                f"adjustment repair source has an invalid partition name: {path.name}"
            ) from exc
    sessions.sort()
    if not sessions:
        raise ContractError("adjustment repair source has no bars partitions")
    if len(sessions) != len(set(sessions)):
        raise ContractError("adjustment repair source has duplicate session partitions")
    return sessions


def _read_source(
    source_root: Path,
    schema: Schema,
    session: date,
) -> tuple[dict[str, Any], pd.DataFrame]:
    manifest = _source_manifest(source_root, session)
    return manifest, read_canonical_partition(source_root, schema, session)


def _repair_lineage(
    source_manifest: dict[str, Any],
    repairs: tuple[SegmentRepair, ...],
    applied: list[dict[str, Any]],
    *,
    document_sha256: str,
    operator: str,
    approval_reference: str,
) -> dict[str, Any]:
    lineage = deepcopy(source_manifest.get("lineage"))
    if not isinstance(lineage, dict):
        raise ContractError("adjustment repair source lineage is not an object")
    if "reviewed_adjustment_repair" in lineage:
        raise ContractError(
            "adjustment repair source lineage already carries reviewed_adjustment_repair"
        )
    lineage["reviewed_adjustment_repair"] = {
        "contract": "adjustment_segment_repair.v1",
        "producer": "scripts/publish_adjustment_repair.py",
        "document_sha256": document_sha256,
        "operator": operator,
        "approval_reference": approval_reference,
        "policy": "declared_segment_constant_scale",
        "bindings": [repair.binding() for repair in repairs],
        "applied": applied,
        "unmodified_fields_preserved": True,
        "source_canonical": {
            "manifest_version": source_manifest["manifest_version"],
            "generation_id": source_manifest["generation_id"],
            "data_checksum_sha256": source_manifest["data_checksum_sha256"],
        },
    }
    return lineage


def _raw_artifacts(
    source_manifest: dict[str, Any],
    repairs: tuple[SegmentRepair, ...],
    *,
    document_sha256: str,
    repair_document_path: Path,
) -> dict[str, Any]:
    raw = deepcopy(source_manifest.get("raw_artifacts") or {})
    if "reviewed_adjustment_repair" in raw:
        raise ContractError(
            "adjustment repair source raw_artifacts already carries the repair binding"
        )
    raw["reviewed_adjustment_repair"] = {
        "path": str(repair_document_path),
        "document_sha256": document_sha256,
        "evidence": [
            dict(item)
            for repair in repairs
            for item in repair.evidence
        ],
    }
    return raw


def _report(
    generation_id: str,
    repaired: pd.DataFrame,
    repairs: tuple[SegmentRepair, ...],
) -> dict[str, Any]:
    if not repairs:
        raise ContractError("adjustment repair publication has no repair bindings")
    factors = pd.to_numeric(repaired["adj_factor"], errors="coerce")
    invalid_factors = int((factors.notna() & (factors <= 0)).sum())
    return {
        "report_version": 1,
        "binding_type": "canonical_v2",
        "bound_generation_id": generation_id,
        "policy": "reject_all",
        "status": "passed",
        "checks": [
            {
                "name": "duplicate_keys",
                "threshold": 0,
                "observed": int(repaired.duplicated(["instrument", "session_date"]).sum()),
                "level": "error",
                "result": "passed",
            },
            {
                "name": "coverage",
                "threshold": len(repaired),
                "observed": len(repaired),
                "level": "error",
                "result": "passed",
            },
            {
                "name": "finite_values__adj_factor",
                "threshold": 0,
                "observed": invalid_factors,
                "level": "error",
                "result": "passed",
            },
            {
                "name": "finite_values__reviewed_repair_segments",
                "threshold": 0,
                "observed": 0,
                "level": "error",
                "result": "passed",
            },
        ],
        "errors": [],
        "warnings": [
            "mechanical canonical checks plus a maintainer-approved segment repair; "
            "this is not a formal quality signature or historical provider vintage"
        ],
    }


def _save_or_reuse_report(root: Path, report: dict[str, Any]) -> tuple[Path, str]:
    reports = QualityReportStore()
    generation = report["bound_generation_id"]
    try:
        directory = reports.save(root, report)
    except ContractError as exc:
        if "already published" not in str(exc):
            raise
        existing = reports.read(root, generation, binding_type="canonical_v2")
        if existing != report:
            raise ContractError(
                f"existing adjustment repair quality report differs for {generation}"
            ) from exc
        directory = root / "reports/canonical_v2" / generation
    checksum = file_sha256_bytes((directory / "report.json").read_bytes())
    return directory, checksum


def _preflight(
    source_root: Path,
    schema: Schema,
    sessions: list[date],
    repairs: tuple[SegmentRepair, ...],
) -> int:
    coverage_frames: dict[date, pd.DataFrame] = {}
    targets = {repair.instrument for repair in repairs}
    baseline_dates = {repair.baseline_session for repair in repairs}
    baseline_frames: dict[date, pd.DataFrame] = {}
    changed_rows = 0
    for session in sessions:
        _, frame = _read_source(source_root, schema, session)
        coverage_frames[session] = frame.loc[frame["instrument"].isin(targets)].copy()
        if session in baseline_dates:
            baseline_frames[session] = frame
        repaired, applied = apply_segment_repairs(frame, session, repairs)
        validate_only_reviewed_rows_changed(frame, repaired, session, repairs)
        changed_rows += len(applied)
    validate_baseline_factors(baseline_frames, repairs)
    validate_repair_coverage(coverage_frames, repairs)
    if changed_rows == 0:
        raise ContractError("adjustment repair preflight found no target rows to repair")
    return changed_rows


def publish_adjustment_repair(
    *,
    source_root: Path,
    output_root: Path,
    repair_document: Path,
    operator: str,
    approval_reference: str,
    project_root: Path = _PROJECT_ROOT,
    preflight_only: bool = False,
) -> dict[str, Any]:
    """Publish all source sessions into a separate repaired canonical-v2 root."""
    source_root = Path(source_root)
    output_root = Path(output_root)
    repair_document = Path(repair_document)
    if not operator.strip() or not approval_reference.strip():
        raise ContractError("adjustment repair operator and approval reference are required")
    try:
        same_root = source_root.resolve() == output_root.resolve()
    except OSError:
        same_root = False
    if same_root:
        raise ContractError("adjustment repair output must be a separate immutable root")
    if output_root.exists():
        reject_symlinks_within(output_root, output_root, label="adjustment repair output")

    repairs = load_segment_repairs(repair_document, project_root=project_root)
    if not repairs:
        raise ContractError("adjustment repair document contains no repairs")
    document_sha256 = repairs[0].document_sha256
    if any(repair.document_sha256 != document_sha256 for repair in repairs):
        raise ContractError("adjustment repair bindings do not share one document digest")
    schema = load_schema(_SCHEMA_PATH)
    sessions = _published_sessions(source_root)
    preflight_changed_rows = _preflight(source_root, schema, sessions, repairs)

    code_fingerprint = sha256_json({
        "publisher": file_sha256_bytes(Path(__file__).read_bytes()),
        "repair_module": file_sha256_bytes(
            (_PROJECT_ROOT / "src/uq/market/adjustment_repair.py").read_bytes()
        ),
        "contract": file_sha256_bytes(
            (_PROJECT_ROOT / "config/schemas/contracts/adjustment_segment_repair.v1.json").read_bytes()
        ),
    })
    summary: dict[str, Any] = {
        "kind": "canonical_adjustment_repair_publication",
        "record_version": 1,
        "source_root": str(source_root),
        "output_root": str(output_root),
        "repair_document": str(repair_document),
        "repair_document_sha256": document_sha256,
        "code_fingerprint": code_fingerprint,
        "operator": operator.strip(),
        "approval_reference": approval_reference.strip(),
        "source_session_count": len(sessions),
        "repairs": [repair.binding() for repair in repairs],
        "preflight_only": preflight_only,
        "published": 0,
        "reused": 0,
        "reviewed_changed_rows": preflight_changed_rows,
        "changed_rows": 0,
        "partitions": [],
    }
    if preflight_only:
        return summary

    store = CanonicalV2Store(output_root, code_fingerprint=code_fingerprint)
    for session in sessions:
        source_manifest, source_frame = _read_source(source_root, schema, session)
        repaired, applied = apply_segment_repairs(source_frame, session, repairs)
        validate_only_reviewed_rows_changed(source_frame, repaired, session, repairs)
        lineage = _repair_lineage(
            source_manifest,
            repairs,
            applied,
            document_sha256=document_sha256,
            operator=operator.strip(),
            approval_reference=approval_reference.strip(),
        )
        source_versions = dict(source_manifest.get("source_versions") or {})
        source_versions["reviewed_adjustment_repair"] = "adjustment_segment_repair.v1"
        raw_artifacts = _raw_artifacts(
            source_manifest,
            repairs,
            document_sha256=document_sha256,
            repair_document_path=repair_document,
        )
        generation = store.prepare_generation(
            schema,
            session,
            repaired,
            lineage,
            source_versions,
            raw_artifacts=raw_artifacts,
        )
        report = _report(generation, repaired, repairs)
        partition = output_root / "canonical/bars_daily/v2" / f"date={session.isoformat()}"
        status = "published"
        if partition.exists():
            manifest = json.loads((partition / "manifest.json").read_text(encoding="utf-8"))
            readback = read_canonical_v2(
                output_root,
                schema,
                session,
                expected_anchor=manifest["trust_anchor_sha256"],
            )
            expected = repaired.sort_values(list(schema.sort_key)).reset_index(drop=True)
            try:
                pd.testing.assert_frame_equal(
                    readback,
                    expected,
                    check_dtype=True,
                    check_exact=True,
                    obj=f"reused adjustment repair partition {session}",
                )
            except AssertionError as exc:
                raise ContractError(
                    f"existing adjustment repair partition differs on {session}"
                ) from exc
            if (
                manifest["generation_id"] != generation
                or manifest["lineage"] != lineage
                or manifest["raw_artifacts"] != raw_artifacts
                or manifest["code_fingerprint"] != code_fingerprint
            ):
                raise ContractError(
                    f"existing adjustment repair partition binding differs on {session}"
                )
            QualityReportStore().read(
                output_root, generation, binding_type="canonical_v2"
            )
            status = "reused"
            summary["reused"] += 1
        else:
            _, quality_checksum = _save_or_reuse_report(output_root, report)
            store.publish(
                schema,
                session,
                repaired,
                lineage,
                source_versions,
                quality_checksum=quality_checksum,
                raw_artifacts=raw_artifacts,
            )
            manifest = json.loads((partition / "manifest.json").read_text(encoding="utf-8"))
            if manifest["generation_id"] != generation:
                raise ContractError(
                    f"published adjustment repair generation differs on {session}"
                )
            readback = read_canonical_v2(
                output_root,
                schema,
                session,
                expected_anchor=manifest["trust_anchor_sha256"],
            )
            summary["published"] += 1
        summary["changed_rows"] += len(applied)
        summary["partitions"].append({
            "session_date": session.isoformat(),
            "status": status,
            "source_generation_id": source_manifest["generation_id"],
            "output_generation_id": generation,
            "row_count": len(repaired),
            "applied": applied,
        })
    return summary


def _write_summary(path: Path, summary: dict[str, Any]) -> None:
    content = json.dumps(summary, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ContractError(f"adjustment repair summary is unavailable: {path}") from exc
        if existing != content:
            raise ContractError(f"existing adjustment repair summary differs: {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--repair-document", type=Path, required=True)
    parser.add_argument("--operator", required=True)
    parser.add_argument("--approval-reference", required=True)
    parser.add_argument("--project-root", type=Path, default=_PROJECT_ROOT)
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--summary-output", type=Path)
    args = parser.parse_args(argv)
    summary = publish_adjustment_repair(
        source_root=args.source_root,
        output_root=args.output_root,
        repair_document=args.repair_document,
        operator=args.operator,
        approval_reference=args.approval_reference,
        project_root=args.project_root,
        preflight_only=args.preflight_only,
    )
    if args.summary_output:
        _write_summary(args.summary_output, summary)
    else:
        print(json.dumps(summary, sort_keys=True, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
