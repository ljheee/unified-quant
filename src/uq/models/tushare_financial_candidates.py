"""Diagnostic financial factors from reviewed raw Tushare response snapshots.

Backfilled statements do not prove what a provider showed at a historical
decision time. The builder enforces announcement-date lag but always marks its
output ineligible for strict PIT promotion until provider vintages are proved.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import shutil
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

from ..contracts.canonical_v2 import file_sha256_bytes, fsync_dir, fsync_tree
from ..contracts.gate_contracts import sha256_json, validate_contract
from ..contracts.paths import reject_symlinks_within
from ..contracts.tushare_dependency import TushareDependencyStore
from ..errors import ContractError
from ..factors.repro_staging import environment_profile
from .tushare_factor_candidates import _canonical_calendar, _instrument, _parquet_bytes, _trade_date


_FIELDS = {
    "income": ("total_revenue", "n_income_attr_p"),
    "cashflow": ("n_cashflow_act",),
    "balancesheet": ("total_assets", "total_liab"),
}
_FACTOR_DEFINITIONS = [
    {"name": "profit_cash_conversion", "version": "1.0.0",
     "sources": ["income.n_income_attr_p", "cashflow.n_cashflow_act"],
     "formula": "operating cash flow / attributable profit when profit > 0"},
    {"name": "revenue_growth_yoy", "version": "1.0.0",
     "sources": ["income.total_revenue"],
     "formula": "current cumulative revenue / visible same-quarter prior-year revenue - 1"},
    {"name": "debt_to_assets", "version": "1.0.0",
     "sources": ["balancesheet.total_liab", "balancesheet.total_assets"],
     "formula": "total liabilities / total assets when assets > 0"},
]
_PANEL_COLUMNS = [
    "decision_date", "instrument", "report_period", "statement_announced_on",
    "profit_cash_conversion", "revenue_growth_yoy", "debt_to_assets", "source_status",
]
_FACTOR_COLUMNS = ("profit_cash_conversion", "revenue_growth_yoy", "debt_to_assets")


@dataclass(frozen=True)
class FinancialFactorCandidateBundle:
    factors: pd.DataFrame
    manifest: dict[str, Any]


def financial_factor_rows_sha256(frame: pd.DataFrame) -> str:
    """Stable row identity shared by the publisher, reader and screen builder."""
    if not isinstance(frame, pd.DataFrame) or frame.columns.tolist() != _PANEL_COLUMNS:
        raise ContractError("financial candidate panel has invalid columns")
    rows = []
    for raw in frame.to_dict("records"):
        row: dict[str, Any] = {}
        for name in _PANEL_COLUMNS:
            value = raw[name]
            if name in _FACTOR_COLUMNS:
                if isinstance(value, bool):
                    raise ContractError(f"financial candidate factor {name} is invalid")
                if pd.isna(value):
                    row[name] = None
                else:
                    try:
                        number = float(value)
                    except (TypeError, ValueError) as exc:
                        raise ContractError(f"financial candidate factor {name} is invalid") from exc
                    if not math.isfinite(number):
                        raise ContractError(f"financial candidate factor {name} is not finite")
                    row[name] = number
            elif pd.isna(value):
                row[name] = None
            elif isinstance(value, str):
                row[name] = value
            else:
                raise ContractError(f"financial candidate field {name} must be text")
        rows.append(row)
    return sha256_json(rows)


def _optional_day(value: object, *, label: str) -> date | None:
    if value is None or (not isinstance(value, (list, dict)) and bool(pd.isna(value))):
        return None
    return _trade_date(value, label=label)


def _number(value: object, *, label: str) -> float | None:
    if value is None or (not isinstance(value, (list, dict)) and bool(pd.isna(value))):
        return None
    if isinstance(value, bool):
        raise ContractError(f"financial source {label} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ContractError(f"financial source {label} must be numeric") from exc
    if not math.isfinite(number):
        raise ContractError(f"financial source {label} must be finite")
    return number


def _ratio(numerator: float | None, denominator: float | None, *, label: str) -> float | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    result = numerator / denominator
    if not math.isfinite(result):
        raise ContractError(f"financial candidate {label} is not finite")
    return result


def _code(value: object, *, label: str, allowed: set[int]) -> str:
    if isinstance(value, bool):
        raise ContractError(f"financial source {label} is invalid")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ContractError(f"financial source {label} is invalid") from exc
    if not math.isfinite(number) or not number.is_integer() or int(number) not in allowed:
        raise ContractError(f"financial source {label} is invalid")
    return str(int(number))


def _normalized_rows(dataset: str, frame: pd.DataFrame, query: Mapping[str, Any]) -> list[dict[str, Any]]:
    needed = {"ts_code", "ann_date", "end_date", "report_type", "comp_type", *_FIELDS[dataset]}
    needed.add("f_ann_date")
    if needed - set(frame):
        raise ContractError(f"{dataset} snapshot lacks financial fields: {sorted(needed - set(frame))}")
    if not isinstance(query, dict) or not isinstance(query.get("ts_code"), str):
        raise ContractError(f"{dataset} financial snapshot requires an exact ts_code query")
    expected = _instrument(query["ts_code"])
    rows = []
    for raw in frame.to_dict("records"):
        instrument = _instrument(raw["ts_code"])
        if instrument != expected:
            raise ContractError(f"{dataset} snapshot contains another instrument")
        report_type = _code(raw["report_type"], label="report_type", allowed=set(range(1, 13)))
        if report_type != "1":
            continue  # Only the consolidated cumulative statement is comparable.
        company_type = _code(raw["comp_type"], label="comp_type", allowed={1, 2, 3, 4, 7})
        announced = _trade_date(raw["ann_date"], label=f"{dataset} announcement")
        actual = _optional_day(raw.get("f_ann_date"), label=f"{dataset} actual announcement")
        visible_day = max(announced, actual) if actual is not None else announced
        period = _trade_date(raw["end_date"], label=f"{dataset} report period")
        if period >= visible_day:
            raise ContractError(f"{dataset} report period is not before announcement")
        values = {field: _number(raw[field], label=f"{dataset}.{field}") for field in _FIELDS[dataset]}
        if (dataset == "income" and values["total_revenue"] is not None
                and values["total_revenue"] < 0):
            raise ContractError("financial revenue must be nonnegative")
        if dataset == "balancesheet" and any(
            values[field] is not None and values[field] < 0 for field in _FIELDS[dataset]
        ):
            raise ContractError("financial balance-sheet amounts must be nonnegative")
        rows.append({"instrument": instrument, "period": period, "visible_day": visible_day,
                     "company_type": company_type, "values": values})
    return rows


def _visible_revisions(
    records: list[dict[str, Any]], cutoff: date,
) -> dict[tuple[str, date], dict[str, Any]]:
    chosen: dict[tuple[str, date], dict[str, Any]] = {}
    for item in records:
        if item["visible_day"] >= cutoff or item["company_type"] != "1":
            continue
        key = item["instrument"], item["period"]
        old = chosen.get(key)
        if old is not None and old["visible_day"] == item["visible_day"] and old["values"] != item["values"]:
            raise ContractError("conflicting financial revisions share one announcement day")
        if old is None or item["visible_day"] > old["visible_day"]:
            chosen[key] = item
    return chosen


def build_financial_factor_candidates(
    *, source_root: Path | str, bars_root: Path | str,
    snapshot_generations: Mapping[str, Sequence[str]], decision_sessions: Sequence[date],
) -> FinancialFactorCandidateBundle:
    """Build three financial factors from exact, checksum-verified per-stock snapshots."""
    if (not isinstance(snapshot_generations, Mapping)
            or set(snapshot_generations) != set(_FIELDS)
            or any(not isinstance(snapshot_generations[name], (list, tuple))
                   or not snapshot_generations[name] for name in _FIELDS)):
        raise ContractError("financial candidates require income, cashflow and balancesheet snapshots")
    if not decision_sessions or any(type(day) is not date for day in decision_sessions):
        raise ContractError("financial decision sessions must be non-empty dates")
    sessions = list(decision_sessions)
    if sessions != sorted(set(sessions)):
        raise ContractError("financial decision sessions must be ordered and unique")
    _, calendar = _canonical_calendar(Path(bars_root))
    by_date = {row["session_date"]: row for row in calendar}
    if any(day.isoformat() not in by_date for day in sessions):
        raise ContractError("financial decision date is not in the governed calendar")

    source = TushareDependencyStore(source_root)
    records: dict[str, list[dict[str, Any]]] = defaultdict(list)
    bindings: list[dict[str, Any]] = []
    universe: set[str] = set()
    for dataset in _FIELDS:
        ids = list(snapshot_generations[dataset])
        if any(not isinstance(generation, str) for generation in ids):
            raise ContractError("financial source generations must be strings")
        if len(ids) != len(set(ids)):
            raise ContractError("duplicate financial source generation")
        for generation in ids:
            manifest, frame = source.read_frame(generation, dataset=dataset)
            query = manifest["query"]
            if not isinstance(query, dict) or not isinstance(query.get("ts_code"), str):
                raise ContractError("financial source query must identify one security")
            universe.add(_instrument(query["ts_code"]))
            records[dataset].extend(_normalized_rows(dataset, frame, query))
            bindings.append({
                "dataset": dataset, "generation_id": generation,
                "data_checksum_sha256": manifest["data_artifact"]["checksum_sha256"],
                "source_fetched_at": manifest["source_fetched_at"],
                "row_count": manifest["row_count"],
            })
    if not universe:
        raise ContractError("financial candidate source universe is empty")
    output: list[dict[str, Any]] = []
    for day in sessions:
        visible = {dataset: _visible_revisions(records[dataset], day) for dataset in _FIELDS}
        nonindustrial = {
            item["instrument"] for dataset in _FIELDS for item in records[dataset]
            if item["visible_day"] < day and item["company_type"] != "1"
        }
        for name in sorted(universe):
            common = set.intersection(*(
                {period for instrument, period in visible[dataset] if instrument == name}
                for dataset in _FIELDS
            ))
            row: dict[str, Any] = {
                "decision_date": day.isoformat(), "instrument": name,
                "report_period": None, "statement_announced_on": None,
                "profit_cash_conversion": None, "revenue_growth_yoy": None,
                "debt_to_assets": None, "source_status": "no_common_visible_report",
            }
            if name in nonindustrial:
                row["source_status"] = "unsupported_company_type"
            if common:
                period = max(common)
                income = visible["income"][(name, period)]
                cashflow = visible["cashflow"][(name, period)]
                balance = visible["balancesheet"][(name, period)]
                revenue = income["values"]["total_revenue"]
                profit = income["values"]["n_income_attr_p"]
                operating_cash = cashflow["values"]["n_cashflow_act"]
                assets = balance["values"]["total_assets"]
                liabilities = balance["values"]["total_liab"]
                prior_period = period.replace(year=period.year - 1)
                prior = visible["income"].get((name, prior_period))
                prior_revenue = prior["values"]["total_revenue"] if prior else None
                cash_conversion = _ratio(operating_cash, profit, label="profit cash conversion")
                growth_base = _ratio(revenue, prior_revenue, label="revenue growth")
                leverage = _ratio(liabilities, assets, label="debt to assets")
                row.update({
                    "report_period": period.isoformat(),
                    "statement_announced_on": max(
                        income["visible_day"], cashflow["visible_day"], balance["visible_day"]
                    ).isoformat(),
                    "profit_cash_conversion": cash_conversion,
                    "revenue_growth_yoy": growth_base - 1 if growth_base is not None else None,
                    "debt_to_assets": leverage,
                    "source_status": "historical_provider_vintage_unverified",
                })
            output.append(row)
    frame = pd.DataFrame(output, columns=_PANEL_COLUMNS)
    artifact = _parquet_bytes(frame)
    manifest = {
        "contract_version": 1, "kind": "tushare_financial_factor_candidate",
        "availability_policy": "announced_before_decision_session_backfill_v1",
        "strict_pit_eligible": False, "historical_vintage_verified": False,
        "source_coverage_verified": False,
        "builder_code_sha256": file_sha256_bytes(Path(__file__).read_bytes()),
        "dependency_lock_sha256": environment_profile()["lockfile_sha256"],
        "factor_definitions": _FACTOR_DEFINITIONS,
        "calendar_sessions": [by_date[day.isoformat()] for day in sessions],
        "source_snapshots": sorted(bindings, key=lambda row: (row["dataset"], row["generation_id"])),
        "factor_rows_sha256": financial_factor_rows_sha256(frame),
        "factor_artifact": {"filename": "factors.parquet", "checksum_sha256": file_sha256_bytes(artifact),
                            "row_count": len(frame), "columns": _PANEL_COLUMNS},
    }
    manifest["generation_id"] = sha256_json(manifest)
    validate_contract("tushare_financial_factor_candidate.v1.json", manifest)
    return FinancialFactorCandidateBundle(frame, manifest)


class FinancialFactorCandidateStore:
    """Immutable diagnostic store; every read verifies bytes and optional lineage."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    @staticmethod
    def _read_directory(directory: Path, generation: str) -> dict[str, Any]:
        manifest_path = directory / "manifest.json"
        if manifest_path.is_symlink():
            raise ContractError("financial candidate manifest is a symbolic link")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ContractError("financial candidate manifest is unreadable") from exc
        validate_contract("tushare_financial_factor_candidate.v1.json", manifest)
        if (manifest["generation_id"] != generation
                or sha256_json({key: value for key, value in manifest.items()
                                if key != "generation_id"}) != generation):
            raise ContractError("financial candidate manifest identity mismatch")
        artifact = manifest["factor_artifact"]
        path = directory / artifact["filename"]
        if path.is_symlink() or not path.is_file():
            raise ContractError("financial candidate artifact is unavailable")
        data = path.read_bytes()
        if file_sha256_bytes(data) != artifact["checksum_sha256"]:
            raise ContractError("financial candidate artifact checksum mismatch")
        try:
            frame = pd.read_parquet(path)
        except (ImportError, OSError, ValueError) as exc:
            raise ContractError("financial candidate artifact is unreadable") from exc
        if len(frame) != artifact["row_count"] or frame.columns.tolist() != artifact["columns"]:
            raise ContractError("financial candidate artifact shape mismatch")
        if financial_factor_rows_sha256(frame) != manifest["factor_rows_sha256"]:
            raise ContractError("financial candidate row identity mismatch")
        return {"manifest": manifest, "factors": frame}

    def publish(self, bundle: FinancialFactorCandidateBundle) -> dict[str, Any]:
        manifest = bundle.manifest
        validate_contract("tushare_financial_factor_candidate.v1.json", manifest)
        generation = manifest["generation_id"]
        if sha256_json({key: value for key, value in manifest.items()
                        if key != "generation_id"}) != generation:
            raise ContractError("financial candidate generation identity mismatch")
        if financial_factor_rows_sha256(bundle.factors) != manifest["factor_rows_sha256"]:
            raise ContractError("financial candidate rows changed after construction")
        artifact = _parquet_bytes(bundle.factors)
        if file_sha256_bytes(artifact) != manifest["factor_artifact"]["checksum_sha256"]:
            raise ContractError("financial candidate bytes changed after construction")
        family = self.root / "tushare_financial_factor_candidates"
        directory = family / f"generation={generation}"
        lock_path = family / "publication.lock"
        reject_symlinks_within(self.root, family, label="financial candidate store path")
        family.mkdir(parents=True, exist_ok=True)
        reject_symlinks_within(self.root, lock_path, label="financial candidate store lock")
        reject_symlinks_within(self.root, directory, label="financial candidate store generation")
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if directory.exists():
                existing = self.read(generation)
                if existing["manifest"] != manifest:
                    raise ContractError("immutable financial candidate has conflicting metadata")
                return manifest
            staging = family / f".staging_{uuid.uuid4().hex}"
            reject_symlinks_within(self.root, staging, label="financial candidate staging")
            staging.mkdir()
            try:
                (staging / "factors.parquet").write_bytes(artifact)
                (staging / "manifest.json").write_text(
                    json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                fsync_tree(staging)
                staged = self._read_directory(staging, generation)
                if staged["manifest"] != manifest:
                    raise ContractError("staged financial candidate manifest changed")
                os.replace(staging, directory)
                fsync_dir(family)
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
                raise
        return manifest

    def read(
        self, generation: str, *, source_root: Path | str | None = None,
        bars_root: Path | str | None = None,
    ) -> dict[str, Any]:
        if (not isinstance(generation, str) or len(generation) != 64
                or any(char not in "0123456789abcdef" for char in generation)):
            raise ContractError("invalid financial candidate generation")
        directory = self.root / "tushare_financial_factor_candidates" / f"generation={generation}"
        reject_symlinks_within(self.root, directory, label="financial candidate store path")
        if not directory.is_dir() or directory.is_symlink():
            raise ContractError("unpublished financial candidate generation")
        result = self._read_directory(directory, generation)
        if (source_root is None) != (bars_root is None):
            raise ContractError("financial lineage verification needs both source and calendar roots")
        if source_root is not None and bars_root is not None:
            store = TushareDependencyStore(source_root)
            for binding in result["manifest"]["source_snapshots"]:
                upstream, _ = store.read_frame(binding["generation_id"], dataset=binding["dataset"])
                if (upstream["data_artifact"]["checksum_sha256"] != binding["data_checksum_sha256"]
                        or upstream["source_fetched_at"] != binding["source_fetched_at"]
                        or upstream["row_count"] != binding["row_count"]):
                    raise ContractError("financial candidate source lineage changed")
            _, calendar = _canonical_calendar(Path(bars_root))
            by_date = {row["session_date"]: row for row in calendar}
            for row in result["manifest"]["calendar_sessions"]:
                if by_date.get(row["session_date"]) != row:
                    raise ContractError("financial candidate calendar lineage changed")
        return result
