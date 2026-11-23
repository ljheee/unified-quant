#!/usr/bin/env python3
"""Archive retrospective TDX prior closes for first-observation execution facts.

The source response is fetched now. Agreement with a stored Tushare reference
does not prove either value was visible before a historical market open.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import re
import shutil
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from uq.adapters.mootdx_source import MootdxSourceAdapter
from uq.backtest.execution_facts import ExecutionFactsStore, facts_binding
from uq.contracts.canonical_v2 import fsync_dir, fsync_tree
from uq.contracts.gate_contracts import canonical_json, sha256_json, validate_contract
from uq.contracts.paths import reject_symlinks_within
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError
from uq.evaluation.first_observation import audit_tdx_prior_closes, first_observation_targets
from uq.evaluation.metrics import session_dates
from uq.research_chain.provenance import capture_environment
from uq.sources.fetch import FetchStatus


_FIELDS = "ts_code,trade_date,pre_close,up_limit,down_limit"
_BAR_FIELDS = ["session_date", "instrument", "open", "high", "low", "close", "volume", "amount"]
_SUFFIXES = {"SH": "XSHG", "SZ": "XSHE", "BJ": "XBSE"}
_SCHEMA = "tdx_first_observation_audit.v1.json"


def _source_references(
    targets: list[dict[str, Any]], snapshot_root: Path, fetch_report: Path,
) -> tuple[dict[tuple[str, str], float | None], list[dict[str, str]], str]:
    try:
        report_bytes = fetch_report.read_bytes()
        report = json.loads(report_bytes)
    except (OSError, ValueError) as exc:
        raise ContractError("stk_limit fetch report is unavailable or malformed") from exc
    if (not isinstance(report, dict) or report.get("endpoint") != "stk_limit"
            or report.get("status") not in {"published", "already_present"}
            or not isinstance(report.get("results"), list)
            or report.get("query_count") != len(report["results"])):
        raise ContractError("first-observation audit requires a completed stk_limit fetch report")
    by_date: dict[str, dict[str, Any]] = {}
    for item in report["results"]:
        if not isinstance(item, dict) or not isinstance(item.get("query"), dict):
            raise ContractError("stk_limit fetch report contains a malformed query")
        query = item["query"]
        if (set(query) != {"fields", "trade_date"} or query["fields"] != _FIELDS
                or not isinstance(query["trade_date"], str)
                or not re.fullmatch(r"[0-9]{8}", query["trade_date"])
                or item.get("status") not in {"published", "already_present"}):
            raise ContractError("stk_limit fetch report has an unexpected query or status")
        compact = query["trade_date"]
        try:
            day = date.fromisoformat(f"{compact[:4]}-{compact[4:6]}-{compact[6:]}").isoformat()
        except ValueError as exc:
            raise ContractError("stk_limit fetch report has an invalid date") from exc
        if day in by_date:
            raise ContractError("stk_limit fetch report repeats a session")
        by_date[day] = item
    store = TushareDependencyStore(snapshot_root)
    source: dict[tuple[str, str], float | None] = {}
    bindings = []
    for day in sorted({row["date"] for row in targets}):
        item = by_date.get(day)
        if item is None:
            raise ContractError(f"stk_limit fetch report lacks {day}")
        generation = item.get("generation_id")
        if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{64}", generation):
            raise ContractError("stk_limit fetch report has an invalid generation")
        manifest, frame = store.read_frame(generation, dataset="stk_limit")
        if (manifest["query"] != item["query"] or manifest["row_count"] != item.get("row_count")
                or manifest["data_artifact"]["checksum_sha256"] != item.get("data_checksum_sha256")
                or not {"ts_code", "trade_date", "pre_close"} <= set(frame)):
            raise ContractError("stk_limit snapshot disagrees with its fetch report")
        if not frame["trade_date"].astype(str).eq(day.replace("-", "")).all():
            raise ContractError("stk_limit snapshot contains another session")
        values: dict[str, float | None] = {}
        for code, raw in zip(frame["ts_code"], frame["pre_close"]):
            match = re.fullmatch(r"([0-9]{6})\.(SH|SZ|BJ)", str(code))
            if match is None:
                raise ContractError("stk_limit snapshot has an invalid instrument code")
            name = f"{match[1]}.{_SUFFIXES[match[2]]}"
            if name in values:
                raise ContractError("stk_limit snapshot repeats an instrument")
            if raw is None or pd.isna(raw):
                values[name] = None
            else:
                try:
                    value = float(raw)
                except (TypeError, ValueError) as exc:
                    raise ContractError("stk_limit snapshot has an invalid pre_close") from exc
                if not 0 < value < float("inf"):
                    raise ContractError("stk_limit snapshot has an invalid pre_close")
                values[name] = value
        for target in (row for row in targets if row["date"] == day):
            source[(day, target["instrument"])] = values.get(target["instrument"])
        bindings.append({
            "date": day, "generation_id": generation,
            "data_checksum_sha256": manifest["data_artifact"]["checksum_sha256"],
        })
    return source, bindings, hashlib.sha256(report_bytes).hexdigest()


def read_archive(root: Path, generation: str) -> dict[str, Any]:
    """Read an immutable diagnostic and recompute its comparison from saved bars."""
    if not re.fullmatch(r"[0-9a-f]{64}", generation):
        raise ContractError("invalid first-observation archive generation")
    directory = root / "tdx_first_observation_audit" / f"generation={generation}"
    return _read_archive_directory(root, directory, generation)


def _read_archive_directory(root: Path, directory: Path, generation: str) -> dict[str, Any]:
    for filename in ("manifest.json", "raw.csv", "normalized.parquet"):
        reject_symlinks_within(root, directory / filename, label="first-observation archive")
    try:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError("first-observation archive manifest is unavailable") from exc
    validate_contract(_SCHEMA, manifest)
    if manifest["generation_id"] != generation or sha256_json({
        key: value for key, value in manifest.items() if key != "generation_id"
    }) != generation:
        raise ContractError("first-observation archive identity mismatch")
    contents = {}
    for label in ("raw", "normalized"):
        artifact = manifest["artifacts"][label]
        file = directory / artifact["file"]
        try:
            content = file.read_bytes()
        except OSError as exc:
            raise ContractError("first-observation archive artifact is unavailable") from exc
        if (len(content) != artifact["byte_count"]
                or hashlib.sha256(content).hexdigest() != artifact["checksum_sha256"]):
            raise ContractError("first-observation archive artifact checksum mismatch")
        contents[label] = content
    try:
        bars = pd.read_parquet(io.BytesIO(contents["normalized"]))
    except (OSError, ValueError, ImportError) as exc:
        raise ContractError("first-observation normalized bars are unreadable") from exc
    if not bars.empty:
        if {"session_date", "instrument"} - set(bars):
            raise ContractError("first-observation normalized bars lack keys")
        dates = session_dates(bars["session_date"].tolist(), label="first-observation bars")
        if any(not manifest["tdx_fetch"]["requested_start"] <= day <=
                   manifest["tdx_fetch"]["requested_end"] for day in dates):
            raise ContractError("first-observation bar is outside requested history")
    returned = int(bars["instrument"].nunique()) if "instrument" in bars else 0
    if returned != manifest["tdx_fetch"]["returned_symbols"]:
        raise ContractError("first-observation returned symbol count mismatch")
    targets = [{key: row[key] for key in ("date", "instrument", "fact_raw_previous_close_cny")}
               for row in manifest["rows"]]
    source = {(row["date"], row["instrument"]): row["tushare_stk_limit_pre_close_cny"]
              for row in manifest["rows"]}
    computed = audit_tdx_prior_closes(targets, bars, source_preclose=source)
    if computed["rows"] != manifest["rows"] or computed["summary"] != manifest["summary"]:
        raise ContractError("first-observation archive comparison does not reproduce")
    return manifest


def publish_archive(
    root: Path, payload: dict[str, Any], *, raw: bytes, bars: pd.DataFrame,
) -> dict[str, Any]:
    """Stage, verify and atomically publish one bound diagnostic generation."""
    normalized = io.BytesIO()
    bars.to_parquet(normalized, index=False)
    files = {"raw": ("raw.csv", raw), "normalized": ("normalized.parquet", normalized.getvalue())}
    payload = {**payload, "artifacts": {key: {
        "file": name, "checksum_sha256": hashlib.sha256(content).hexdigest(),
        "byte_count": len(content),
    } for key, (name, content) in files.items()}}
    generation = sha256_json(payload)
    manifest = {**payload, "generation_id": generation}
    validate_contract(_SCHEMA, manifest)
    family = root / "tdx_first_observation_audit"
    lock = family / "publication.lock"
    directory = family / f"generation={generation}"
    for path in (family, lock, directory):
        reject_symlinks_within(root, path, label="first-observation archive")
    family.mkdir(parents=True, exist_ok=True)
    with lock.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        if directory.exists():
            if read_archive(root, generation) != manifest:
                raise ContractError("first-observation archive identity conflict")
            return manifest
        staging = family / f".staging-{uuid.uuid4().hex}"
        reject_symlinks_within(root, staging, label="first-observation archive")
        staging.mkdir()
        try:
            for _, (name, content) in files.items():
                (staging / name).write_bytes(content)
            (staging / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
            fsync_tree(staging)
            if _read_archive_directory(root, staging, generation) != manifest:
                raise ContractError("first-observation archive staged readback changed")
            staging.replace(directory)
            fsync_dir(family)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return manifest


def audit(
    facts_root: Path, facts_generation: str, snapshot_root: Path, fetch_report: Path,
    output_root: Path, *, history_start: date, project_root: Path,
    adapter: MootdxSourceAdapter | None = None,
) -> dict[str, Any]:
    fact_manifest, facts = ExecutionFactsStore(facts_root).read(facts_generation)
    targets = first_observation_targets(facts, window_start=fact_manifest["window_start"])
    del facts
    if not targets or len(targets) > 500:
        raise ContractError("first-observation audit target count is empty or exceeds 500")
    end = date.fromisoformat(max(row["date"] for row in targets)) - timedelta(days=1)
    if history_start > end or (end - history_start).days >= 800:
        raise ContractError("first-observation TDX request must fit one bounded history window")
    reference, snapshots, report_digest = _source_references(targets, snapshot_root, fetch_report)
    names = sorted({row["instrument"] for row in targets})
    source = adapter or MootdxSourceAdapter()
    result = source.fetch("bars_daily", names, history_start.isoformat(), end.isoformat(), _BAR_FIELDS)
    if result.status not in {FetchStatus.SUCCESS, FetchStatus.PARTIAL_ROWS, FetchStatus.EMPTY}:
        raise ContractError(f"TDX first-observation fetch failed: {result.status.value}: {result.errors}")
    raw = result.metadata.get("raw_payload", b"")
    if not isinstance(raw, bytes):
        raise ContractError("TDX first-observation raw payload is unavailable")
    compared = audit_tdx_prior_closes(targets, result.rows, source_preclose=reference)
    environment = capture_environment(project_root)
    server = result.metadata.get("server")
    if server is None:
        server = source.connected_server
    if not isinstance(server, (tuple, list)) or len(server) != 2:
        raise ContractError("TDX first-observation server identity is invalid")
    payload = {
        "record_version": 1, "kind": "tdx_first_observation_prior_close_audit",
        "scope": "retrospective_diagnostic_not_open_time_proof",
        "historical_vendor_vintage_verified": False,
        "source_bindings": {
            "execution_facts": facts_binding(fact_manifest),
            "stk_limit_fetch_report_sha256": report_digest,
            "stk_limit_snapshots": snapshots,
        },
        "tdx_fetch": {
            "server": list(server), "status": result.status.value,
            "requested_start": history_start.isoformat(), "requested_end": end.isoformat(),
            "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
            "requested_symbols": len(names),
            "returned_symbols": int(result.rows["instrument"].nunique()) if not result.rows.empty else 0,
            "errors": list(result.errors), "warnings": list(result.warnings),
        },
        "rows": compared["rows"], "summary": compared["summary"],
        "environment_binding": {key: environment[key] for key in (
            "git_head", "code_fingerprint", "environment_lock_digest_sha256")},
    }
    return publish_archive(output_root, payload, raw=raw, bars=result.rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facts-root", type=Path, required=True)
    parser.add_argument("--facts-generation", required=True)
    parser.add_argument("--snapshot-root", type=Path, required=True)
    parser.add_argument("--fetch-report", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--history-start", type=date.fromisoformat, default=date(2024, 1, 1))
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    manifest = audit(
        args.facts_root, args.facts_generation, args.snapshot_root, args.fetch_report,
        args.output_root, history_start=args.history_start, project_root=args.project_root,
    )
    print(json.dumps({
        "generation_id": manifest["generation_id"], "summary": manifest["summary"],
        "scope": manifest["scope"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
