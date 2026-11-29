#!/usr/bin/env python3
"""Calibrate opening-window capacity from governed daily and TDX minute data."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from uq.adapters.mootdx_source import MootdxSourceAdapter
from uq.contracts.canonical_v2 import read_canonical_partition
from uq.contracts.gate_contracts import canonical_json
from uq.contracts.schema import load_schema
from uq.errors import ContractError
from uq.evaluation.execution_liquidity import (
    calibrate_volume_capacity,
    minute_liquidity_observation,
    validate_execution_liquidity_calibration,
)


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "config/schemas/bars_daily.v2.yaml"


def _sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ContractError(f"calibration source file is unavailable: {path}") from exc


def _git_head() -> tuple[str, bool]:
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    dirty = bool(
        subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    return head, dirty


def _partition(
    root: Path, schema: Any, session_date: str
) -> tuple[pd.DataFrame, dict[str, Any]]:
    try:
        day = date.fromisoformat(session_date)
    except (TypeError, ValueError) as exc:
        raise ContractError("calibration date must be an ISO date") from exc
    if day.isoformat() != session_date:
        raise ContractError("calibration date must be canonical")
    manifest_path = root / "canonical/bars_daily/v2" / f"date={session_date}" / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError("calibration canonical manifest is unavailable") from exc
    frame = read_canonical_partition(root, schema, day)
    if set(frame["session_date"].astype(str)) != {session_date}:
        raise ContractError("calibration canonical partition contains another session")
    return frame, manifest


def _session_dates(root: Path) -> list[str]:
    base = root / "canonical/bars_daily/v2"
    try:
        days = sorted(
            child.name.removeprefix("date=")
            for child in base.iterdir()
            if child.is_dir() and child.name.startswith("date=")
        )
    except OSError as exc:
        raise ContractError("calibration canonical root is unavailable") from exc
    if not days:
        raise ContractError("calibration canonical root has no sessions")
    return days


def _select(
    frame: pd.DataFrame,
    *,
    session_date: str,
    decision_volumes: dict[str, float],
    count: int,
    rng: np.random.Generator,
) -> list[dict[str, Any]]:
    if type(count) is not int or count < 1:
        raise ContractError("samples per date must be a positive integer")
    eligible = frame.loc[
        frame["status"].eq("trading")
        & (pd.to_numeric(frame["volume"], errors="coerce") > 0)
        & (pd.to_numeric(frame["amount"], errors="coerce") > 0)
        & frame["instrument"].astype(str).str.endswith((".XSHG", ".XSHE"))
        & frame["instrument"].astype(str).isin(decision_volumes)
    ].copy()
    eligible = eligible.sort_values(
        ["amount", "instrument"], kind="mergesort"
    ).reset_index(drop=True)
    if len(eligible) < count:
        raise ContractError(
            f"calibration date {session_date} has fewer eligible instruments than requested"
        )
    positions = np.linspace(0.10, 0.95, count)
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in positions:
        center = int(round(float(value) * (len(eligible) - 1)))
        lower = max(0, center - 10)
        upper = min(len(eligible), center + 11)
        candidates = eligible.iloc[lower:upper]
        candidates = candidates.loc[
            ~candidates["instrument"].astype(str).isin(seen)
        ]
        if candidates.empty:
            candidates = eligible.loc[
                ~eligible["instrument"].astype(str).isin(seen)
            ]
        picked = candidates.iloc[int(rng.integers(0, len(candidates)))]
        instrument = str(picked["instrument"])
        seen.add(instrument)
        selected.append({
            "split": "",
            "date": session_date,
            "instrument": instrument,
            "daily_volume": float(picked["volume"]),
            "decision_daily_volume": float(decision_volumes[instrument]),
        })
    return selected


def build_calibration_report(
    *,
    train_data_root: Path,
    validation_data_root: Path,
    train_dates: list[str],
    validation_dates: list[str],
    samples_per_date: int,
    seed: int,
    opening_minutes: int,
    minute_participation_cap: float,
    current_volume_participation_cap: float,
    train_quantile: float,
    validation_exceedance_limit: float,
    minimum_samples_per_split: int,
    server: tuple[str, int] | None,
) -> dict[str, Any]:
    schema = load_schema(SCHEMA)
    rng = np.random.default_rng(seed)
    selected: list[dict[str, Any]] = []
    canonical: dict[tuple[str, str], dict[str, Any]] = {}
    decision_manifests: dict[tuple[str, str], dict[str, Any]] = {}
    decision_dates: dict[str, str] = {}
    for split, root, days in (
        ("train", train_data_root, train_dates),
        ("validation", validation_data_root, validation_dates),
    ):
        if days != sorted(set(days)):
            raise ContractError(f"{split} dates must be sorted and unique")
        available = _session_dates(root)
        for session_date in days:
            frame, manifest = _partition(root, schema, session_date)
            if session_date not in available or available.index(session_date) == 0:
                raise ContractError(
                    f"calibration date {session_date} has no preceding governed session"
                )
            decision_date = available[available.index(session_date) - 1]
            decision_frame, decision_manifest = _partition(
                root, schema, decision_date
            )
            decision_volumes = {
                str(row.instrument): float(row.volume)
                for row in decision_frame.itertuples(index=False)
                if (
                    str(row.status) == "trading"
                    and float(row.volume) > 0
                )
            }
            for row in _select(
                frame,
                session_date=session_date,
                decision_volumes=decision_volumes,
                count=samples_per_date,
                rng=rng,
            ):
                row["split"] = split
                row["decision_date"] = decision_date
                selected.append(row)
                canonical[(row["instrument"], row["date"])] = manifest
                decision_manifests[(row["instrument"], row["date"])] = (
                    decision_manifest
                )
                decision_dates[(row["instrument"], row["date"])] = decision_date
    adapter = MootdxSourceAdapter(server=server) if server is not None else MootdxSourceAdapter()
    fetched = adapter.fetch_intraday_minute_batch([
        (row["instrument"], row["date"]) for row in selected
    ])
    samples: list[dict[str, Any]] = []
    excluded_requests: list[dict[str, str]] = []
    for source_row in selected:
        key = source_row["instrument"], source_row["date"]
        result = fetched[key]
        if result.status.value != "success" or len(result.rows) != 240:
            excluded_requests.append({
                "instrument": source_row["instrument"],
                "session_date": source_row["date"],
                "status": result.status.value,
                "detail": "; ".join([*result.errors, *result.warnings]),
            })
            continue
        observation = minute_liquidity_observation(
            result.rows,
            instrument=source_row["instrument"],
            session_date=source_row["date"],
            canonical_daily_volume=source_row["daily_volume"],
            decision_daily_volume=source_row["decision_daily_volume"],
        )
        manifest = canonical[key]
        decision_manifest = decision_manifests[key]
        samples.append({
            "split": source_row["split"],
            **observation,
            "decision_date": decision_dates[key],
            "canonical_manifest_generation_id": manifest["generation_id"],
            "canonical_data_checksum_sha256": manifest["data_checksum_sha256"],
            "decision_manifest_generation_id": decision_manifest["generation_id"],
            "decision_data_checksum_sha256": decision_manifest[
                "data_checksum_sha256"
            ],
            "minute_raw_checksum_sha256": result.raw_checksum_sha256,
            "server": list(result.metadata["server"]),
        })
    calibration = calibrate_volume_capacity(
        samples,
        opening_minutes=opening_minutes,
        minute_participation_cap=minute_participation_cap,
        train_quantile=train_quantile,
        validation_exceedance_limit=validation_exceedance_limit,
        minimum_samples_per_split=minimum_samples_per_split,
        current_volume_participation_cap=current_volume_participation_cap,
    )
    git_head, dirty = _git_head()
    report = {
        "record_version": 1,
        "kind": "execution_liquidity_calibration",
        "publication_scope": (
            "retrospective_sample_diagnostic_not_capacity_certification"
        ),
        "source": {
            "train_data_root": str(train_data_root.resolve()),
            "validation_data_root": str(validation_data_root.resolve()),
            "train_dates": train_dates,
            "validation_dates": validation_dates,
            "samples_per_date": samples_per_date,
            "selection": (
                "trading_a_share_amount_quantiles_with_seeded_neighbourhood"
            ),
            "seed": seed,
        "excluded_requests": excluded_requests,
        },
        "samples": samples,
        "calibration": calibration,
        "code_binding": {
            "git_head": git_head,
            "worktree_dirty": dirty,
            "lockfile_sha256": _sha256(ROOT / "uv.lock"),
        },
    }
    excluded_fraction = len(excluded_requests) / len(selected)
    if excluded_fraction > 0.10:
        raise ContractError(
            f"TDX minute request failure fraction {excluded_fraction:.3f} exceeds 0.10"
        )
    validate_execution_liquidity_calibration(report)
    return report


def _write_immutable(path: Path, report: dict[str, Any]) -> None:
    encoded = canonical_json(report) + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if path.exists():
            if path.read_bytes() == encoded:
                return
            raise ContractError("calibration output already exists with different content")
        staging = path.with_name(f".{path.name}.staging-{os.getpid()}")
        try:
            with staging.open("xb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staging, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if staging.exists():
                staging.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--train-data-root", type=Path, required=True)
    parser.add_argument("--validation-data-root", type=Path, required=True)
    parser.add_argument("--train-dates", nargs="+", required=True)
    parser.add_argument("--validation-dates", nargs="+", required=True)
    parser.add_argument("--samples-per-date", type=int, default=10)
    parser.add_argument("--seed", type=int, default=20261130)
    parser.add_argument("--opening-minutes", type=int, default=5)
    parser.add_argument("--minute-participation-cap", type=float, default=0.05)
    parser.add_argument("--current-volume-participation-cap", type=float, default=0.05)
    parser.add_argument("--train-quantile", type=float, default=0.05)
    parser.add_argument("--validation-exceedance-limit", type=float, default=0.15)
    parser.add_argument("--minimum-samples-per-split", type=int, default=30)
    parser.add_argument("--server")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    server = None
    if args.server is not None:
        try:
            host, port = args.server.rsplit(":", 1)
            server = host, int(port)
        except ValueError as exc:
            parser.error("--server must be HOST:PORT")
    report = build_calibration_report(
        train_data_root=args.train_data_root,
        validation_data_root=args.validation_data_root,
        train_dates=args.train_dates,
        validation_dates=args.validation_dates,
        samples_per_date=args.samples_per_date,
        seed=args.seed,
        opening_minutes=args.opening_minutes,
        minute_participation_cap=args.minute_participation_cap,
        current_volume_participation_cap=args.current_volume_participation_cap,
        train_quantile=args.train_quantile,
        validation_exceedance_limit=args.validation_exceedance_limit,
        minimum_samples_per_split=args.minimum_samples_per_split,
        server=server,
    )
    _write_immutable(args.out, report)
    summary = {
        "status": "execution_liquidity_calibrated_diagnostic",
        "samples": len(report["samples"]),
        **report["calibration"],
        "output": str(args.out),
    }
    print(json.dumps(summary, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
