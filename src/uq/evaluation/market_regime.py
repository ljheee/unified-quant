"""Publish a reproducible retrospective market-state map from governed prices."""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import shutil
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..backtest.execution_facts import RawExecutionPriceStore
from ..contracts.canonical_v2 import fsync_dir, fsync_tree
from ..contracts.gate_contracts import canonical_json, sha256_json, validate_contract
from ..contracts.paths import reject_symlinks_within
from ..errors import ContractError
from ..research_chain.owning_contracts import BacktestMarketDatasetStore
from .benchmark import BenchmarkWeightStore
from .report import _verified_result


_FAMILY = "market_regimes"
_SCHEMA = "market_regime_map.v1.json"
_REGIMES = {"up", "down", "sideways"}


def _generation(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ContractError("invalid market-regime generation")
    return value


def _threshold(value: float) -> float:
    if isinstance(value, bool):
        raise ContractError("market-regime threshold must be numeric")
    try:
        threshold = float(value)
    except (TypeError, ValueError) as exc:
        raise ContractError("market-regime threshold must be numeric") from exc
    if not math.isfinite(threshold) or threshold <= 0 or threshold > 0.05:
        raise ContractError("market-regime threshold must lie in (0, 0.05]")
    return threshold


def _minimum_pairs(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ContractError("minimum paired instruments must be a positive integer")
    return value


def _classify(value: float, threshold: float) -> str:
    if value > threshold:
        return "up"
    if value < -threshold:
        return "down"
    return "sideways"


def _adjusted_prices(raw: pd.DataFrame) -> dict[str, dict[str, float]]:
    required = {"session_date", "instrument", "close", "adj_factor", "status"}
    if required - set(raw):
        raise ContractError("market-regime prices lack required columns")
    work = raw[list(required)].copy()
    parsed_dates = pd.to_datetime(work["session_date"], errors="coerce")
    if parsed_dates.isna().any():
        raise ContractError("market-regime price has an invalid session date")
    work["session_date"] = parsed_dates.dt.strftime("%Y-%m-%d")
    result: dict[str, dict[str, float]] = {}
    seen: set[tuple[str, str]] = set()
    for row in work.itertuples(index=False):
        day = str(row.session_date)
        instrument = str(row.instrument)
        if not instrument:
            raise ContractError("market-regime price has an invalid instrument")
        key = day, instrument
        if key in seen:
            raise ContractError("market-regime prices contain duplicate date/instrument keys")
        seen.add(key)
        if row.status != "trading":
            continue
        try:
            close = float(row.close)
            factor = float(row.adj_factor)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(close) or not math.isfinite(factor) or close <= 0 or factor <= 0:
            continue
        result.setdefault(day, {})[instrument] = close * factor
    return result


def classify_market_regimes(
    raw_prices: pd.DataFrame,
    *,
    calendar_dates: list[str],
    sideways_return_threshold: float = 0.002,
    minimum_paired_instruments: int = 1_000,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Classify returns using only each session and its immediately prior session."""
    threshold = _threshold(sideways_return_threshold)
    minimum_pairs = _minimum_pairs(minimum_paired_instruments)
    if (
        not calendar_dates
        or calendar_dates != sorted(set(calendar_dates))
    ):
        raise ContractError("market-regime calendar must be nonempty, sorted and unique")
    for day in calendar_dates:
        try:
            date.fromisoformat(day)
        except (TypeError, ValueError) as exc:
            raise ContractError("market-regime calendar contains an invalid date") from exc
    by_day = _adjusted_prices(raw_prices)
    available_dates = sorted(by_day)
    daily: list[dict[str, Any]] = []
    regimes: dict[str, str] = {}
    for day in calendar_dates:
        current = by_day.get(day)
        if not current:
            raise ContractError(f"market-regime session has no eligible prices: {day}")
        prior_dates = [value for value in available_dates if value < day]
        if not prior_dates:
            raise ContractError(f"market-regime session has no warmup price: {day}")
        prior_date = prior_dates[-1]
        prior = by_day[prior_date]
        common = sorted(set(prior) & set(current))
        if len(common) < minimum_pairs:
            raise ContractError(
                f"market-regime session has only {len(common)} paired instruments on {day}"
            )
        returns = np.asarray(
            [current[instrument] / prior[instrument] - 1.0 for instrument in common],
            dtype=float,
        )
        if not np.isfinite(returns).all() or (returns <= -1.0).any():
            raise ContractError(f"market-regime return is invalid on {day}")
        median_return = float(np.median(returns))
        mean_return = float(np.mean(returns))
        regime = _classify(median_return, threshold)
        regimes[day] = regime
        daily.append({
            "date": day,
            "prior_session_date": prior_date,
            "paired_instrument_count": len(common),
            "median_adjusted_return": median_return,
            "mean_adjusted_return": mean_return,
            "regime": regime,
        })
    if set(regimes.values()) != _REGIMES:
        counts = {name: sum(value == name for value in regimes.values()) for name in _REGIMES}
        raise ContractError(
            f"market-regime map does not cover all three states: {counts}"
        )
    return daily, regimes


def build_market_regime_map(
    *,
    data_root: Path | str,
    benchmark_weight_root: Path | str,
    benchmark_weight_generation: str,
    benchmark_result_generation: str,
    sideways_return_threshold: float = 0.002,
    minimum_paired_instruments: int = 1_000,
) -> dict[str, Any]:
    """Recompute a state map from one reviewed equal-weight benchmark and raw prices."""
    data_root = Path(data_root).resolve()
    benchmark_weight_root = Path(benchmark_weight_root).resolve()
    _generation(benchmark_weight_generation)
    result, config, _ = _verified_result(data_root, benchmark_result_generation)
    if result["contract_version"] not in {3, 4, 5}:
        raise ContractError("market regimes require a reviewed v3/v4/v5 benchmark result")
    panel, _ = BenchmarkWeightStore(benchmark_weight_root).read(
        benchmark_weight_generation
    )
    if panel["scheme"] != "equal_weight":
        raise ContractError("market regimes require an equal-weight benchmark panel")
    if result.get("portfolio_definition_generation_id") != benchmark_weight_generation:
        raise ContractError("benchmark result does not bind the regime source panel")
    if (
        panel["backtest_config_binding"]["generation_id"] != config["generation_id"]
        or panel["window_start"] != config["start_date"]
        or panel["window_end"] != config["end_date"]
    ):
        raise ContractError("market-regime benchmark panel config/window mismatch")
    expected_targets = [
        {
            "decision_date": item["decision_date"],
            "generation_id": item["generation_id"],
            "manifest_digest_sha256": item["manifest_digest_sha256"],
        }
        for item in panel["partitions"]
    ]
    if result.get("target_weight_bindings") != expected_targets:
        raise ContractError("market-regime result target-weight bindings mismatch")

    market_store = BacktestMarketDatasetStore(data_root)
    calendar_frame = market_store.read_frame(
        config["calendar_binding"]["generation_id"],
        config["calendar_binding"]["checksum_sha256"],
        dataset_type="calendar",
        required_columns={"date"},
    )
    calendar_dates = sorted(calendar_frame["date"].astype(str).unique().tolist())
    if (
        not calendar_dates
        or calendar_dates[0] != config["start_date"]
        or calendar_dates[-1] != config["end_date"]
    ):
        raise ContractError("market-regime calendar differs from the benchmark window")

    raw_store = RawExecutionPriceStore(data_root)
    target_binding, target_raw = raw_store.read_window(
        config["start_date"],
        config["end_date"],
        config["price_source_binding"],
    )
    if target_binding != config["price_source_binding"]:
        raise ContractError("market-regime raw prices differ from the reviewed config")
    warmup_start = (
        date.fromisoformat(config["start_date"]) - timedelta(days=31)
    ).isoformat()
    warmup_end = (
        date.fromisoformat(config["start_date"]) - timedelta(days=1)
    ).isoformat()
    warmup_binding, warmup_raw = raw_store.read_window(
        warmup_start,
        warmup_end,
    )
    raw = pd.concat([warmup_raw, target_raw], ignore_index=True)
    daily, regimes = classify_market_regimes(
        raw,
        calendar_dates=calendar_dates,
        sideways_return_threshold=sideways_return_threshold,
        minimum_paired_instruments=minimum_paired_instruments,
    )
    counts = {
        name: sum(row["regime"] == name for row in daily)
        for name in sorted(_REGIMES)
    }
    draft = {
        "record_version": 1,
        "kind": "market_regime_map",
        "publication_scope": "diagnostic_only_retrospective_market_state",
        "window_start": config["start_date"],
        "window_end": config["end_date"],
        "session_count": len(calendar_dates),
        "classification": {
            "method": "cross_sectional_median_adjusted_close_return",
            "return_basis": "raw_close_times_adj_factor",
            "sideways_abs_threshold": _threshold(sideways_return_threshold),
            "minimum_paired_instruments": _minimum_pairs(
                minimum_paired_instruments
            ),
        },
        "source_bindings": {
            "benchmark_weight_panel": {
                "generation_id": benchmark_weight_generation,
                "manifest_digest_sha256": panel["manifest_digest_sha256"],
                "scheme": "equal_weight",
            },
            "benchmark_result": {
                "generation_id": result["generation_id"],
                "manifest_digest_sha256": result["manifest_digest_sha256"],
            },
            "calendar": {
                "generation_id": config["calendar_binding"]["generation_id"],
                "checksum_sha256": config["calendar_binding"]["checksum_sha256"],
            },
            "target_price_window": target_binding,
            "warmup_price_window": warmup_binding,
        },
        "daily": daily,
        "regimes": regimes,
        "summary": {
            **counts,
            "all_three_states_covered": True,
        },
    }
    generation = sha256_json(draft)
    draft["generation_id"] = generation
    validate_contract(_SCHEMA, draft)
    return draft


class MarketRegimeStore:
    """Immutable content-addressed store for retrospective market-state maps."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def _directory(self, generation: str) -> Path:
        directory = self.root / _FAMILY / f"generation={_generation(generation)}"
        reject_symlinks_within(self.root, directory, label="market-regime store")
        return directory

    def _read_directory(self, directory: Path, generation: str) -> dict[str, Any]:
        path = directory / "manifest.json"
        reject_symlinks_within(self.root, path, label="market-regime manifest")
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ContractError("market-regime manifest is unavailable or malformed") from exc
        validate_contract(_SCHEMA, manifest)
        if (
            manifest["generation_id"] != generation
            or sha256_json({
                key: value for key, value in manifest.items()
                if key != "generation_id"
            }) != generation
        ):
            raise ContractError("market-regime manifest identity mismatch")
        dates = [row["date"] for row in manifest["daily"]]
        if (
            len(dates) != manifest["session_count"]
            or dates != sorted(set(dates))
            or dates[0] != manifest["window_start"]
            or dates[-1] != manifest["window_end"]
            or manifest["regimes"] != {
                row["date"]: row["regime"] for row in manifest["daily"]
            }
        ):
            raise ContractError("market-regime daily calendar or mapping mismatch")
        threshold = manifest["classification"]["sideways_abs_threshold"]
        observed_counts = {
            name: 0 for name in _REGIMES
        }
        for row in manifest["daily"]:
            expected = _classify(float(row["median_adjusted_return"]), threshold)
            if row["regime"] != expected:
                raise ContractError("market-regime label disagrees with its return")
            observed_counts[expected] += 1
        if (
            observed_counts != {
                name: manifest["summary"][name] for name in _REGIMES
            }
            or set(manifest["regimes"].values()) != _REGIMES
            or manifest["summary"]["all_three_states_covered"] is not True
        ):
            raise ContractError("market-regime summary does not cover all three states")
        return manifest

    def publish(self, manifest: dict[str, Any]) -> dict[str, Any]:
        validate_contract(_SCHEMA, manifest)
        generation = manifest["generation_id"]
        expected = sha256_json({
            key: value for key, value in manifest.items() if key != "generation_id"
        })
        if generation != expected:
            raise ContractError("market-regime manifest identity mismatch")
        family = self.root / _FAMILY
        reject_symlinks_within(self.root, family, label="market-regime store")
        family.mkdir(parents=True, exist_ok=True)
        lock_path = family / "publication.lock"
        reject_symlinks_within(self.root, lock_path, label="market-regime lock")
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            target = self._directory(generation)
            if target.exists():
                existing = self._read_directory(target, generation)
                if canonical_json(existing) != canonical_json(manifest):
                    raise ContractError("market-regime identity collision")
                return existing
            staging = family / f".staging-{uuid.uuid4().hex}"
            reject_symlinks_within(self.root, staging, label="market-regime staging")
            staging.mkdir()
            try:
                (staging / "manifest.json").write_bytes(
                    canonical_json(manifest) + b"\n"
                )
                fsync_tree(staging)
                if canonical_json(self._read_directory(staging, generation)) != canonical_json(
                    manifest
                ):
                    raise ContractError("staged market-regime manifest changed")
                os.replace(staging, target)
                fsync_dir(family)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        return manifest

    def read(self, generation: str) -> dict[str, Any]:
        return self._read_directory(self._directory(generation), generation)

    @staticmethod
    def evaluation_binding(manifest: dict[str, Any]) -> dict[str, Any]:
        validate_contract(_SCHEMA, manifest)
        return {
            "generation_id": manifest["generation_id"],
            "window_start": manifest["window_start"],
            "window_end": manifest["window_end"],
            "classification": manifest["classification"],
            "summary": manifest["summary"],
            "regimes_checksum_sha256": sha256_json(manifest["regimes"]),
            "source_bindings": manifest["source_bindings"],
        }


def read_market_regime_evaluation_inputs(
    root: Path | str,
    generation: str,
    *,
    start: str,
    end: str,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Load an immutable regime map and enforce exact evaluation-window coverage."""
    manifest = MarketRegimeStore(root).read(generation)
    if manifest["window_start"] != start or manifest["window_end"] != end:
        raise ContractError("market-regime window differs from the evaluation window")
    return dict(manifest["regimes"]), MarketRegimeStore.evaluation_binding(manifest)
