#!/usr/bin/env python3
"""Publish checksum-pinned annual top-20 candidate weights through owning stores."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pandas as pd

from uq.errors import ContractError
from uq.portfolio.builder import TargetWeightStore
from uq.research_chain.cli import _CommandDecisionProvider, _decision_provider_for_family
from uq.research_chain.owning_contracts import BacktestMarketDatasetStore


REPORT_SHA256 = "7e7f0ed21f725ece3a7114151f63a0872ce1bf618985647afb70755a2800ad4d"
TARGET_SHA256 = "eced0a35e3b00d36dda6375371c1c31e35425c8342717494806c65e918d648fd"
PREDICTION_SHA256 = {
    "qlib_linear": "227cce91e9d2fdbf9f9afa9cd99f5612c8c81ef685c4f6856952a4d66be7934c",
    "lightgbm": "3fdb455810b45ce18e9bfac39c785c7121737c28ad52cff72c446e4e498a2b8f",
}


def _read_report(path: Path) -> tuple[dict[str, Any], pd.DataFrame]:
    try:
        report_raw = path.read_bytes()
        report = json.loads(report_raw.decode("utf-8"))
        target_path = path.parent / report["target_artifact"]["path"]
        target_raw = target_path.read_bytes()
    except (OSError, UnicodeError, ValueError, KeyError) as exc:
        raise ContractError("annual target candidate input is unavailable") from exc
    if (hashlib.sha256(report_raw).hexdigest() != REPORT_SHA256
            or hashlib.sha256(target_raw).hexdigest() != TARGET_SHA256
            or report.get("kind") != "annual_builder_target_candidate_diagnostic"
            or report.get("target_artifact", {}).get("rows") != 9760):
        raise ContractError("annual target candidate checksum or lineage mismatch")
    frame = pd.read_parquet(target_path)
    if frame.columns.tolist() != ["model", "date", "instrument", "target_weight"]:
        raise ContractError("annual target candidate columns differ")
    if frame.duplicated(["model", "date", "instrument"]).any():
        raise ContractError("annual target candidates contain duplicate keys")
    return report, frame


def _provider(path: Path):
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError("target quality provider document is unavailable") from exc
    command = document.get("provider_command") if isinstance(document, dict) else None
    if (document.get("provider_id") != "external-model-quality-reviewer-v1"
            or not isinstance(command, list) or not command
            or not all(isinstance(item, str) and item for item in command)):
        raise ContractError("target quality provider document is invalid")
    return _decision_provider_for_family(
        _CommandDecisionProvider(
            command=command,
            provider_config_ref=document.get(
                "provider_config_ref", "annual-target-candidate-publisher"
            ),
        ),
        "target_weights",
    )


def publish_candidates(
    *,
    report_path: Path,
    output_root: Path,
    provider_path: Path,
    excluded_instruments: set[str],
) -> dict[str, Any]:
    report, candidates = _read_report(report_path)
    definition = report["candidate_definition"]
    provider = _provider(provider_path)
    store = TargetWeightStore(output_root)
    publications: dict[str, dict[str, dict[str, Any]]] = {}
    for model, model_frame in candidates.groupby("model", sort=True):
        if model not in PREDICTION_SHA256:
            raise ContractError(f"unsupported annual target model: {model}")
        previous = None
        publications[model] = {}
        for day, day_frame in model_frame.groupby("date", sort=True):
            frame = day_frame[["instrument", "target_weight"]].rename(
                columns={"target_weight": "weight"}
            )
            frame = frame.loc[~frame["instrument"].isin(excluded_instruments)]
            frame = frame.sort_values("instrument").reset_index(drop=True)
            if len(frame) > 20 or frame["instrument"].duplicated().any():
                raise ContractError("annual target partition exceeds its frozen top-20 policy")
            total = float(frame["weight"].sum())
            manifest = {
                "contract_version": 1,
                "schema_version": "1.0.0",
                "decision_date": str(day),
                "portfolio_definition_generation_id": definition["generation_id"],
                "prediction_set_generation_id": PREDICTION_SHA256[model],
                "universe_snapshot_generation_id": definition[
                    "universe_snapshot_generation_id"
                ],
                "instrument_count": len(frame),
                "total_stock_weight": total,
                "cash_reserve": definition["constraints"]["cash_reserve"],
                "previous_target_weights_generation_id": previous,
                "weights_file": "data.parquet",
                "weights_checksum_sha256": "0" * 64,
                "columns": ["instrument", "weight"],
                "dtypes": {"instrument": "string", "weight": "float64"},
                "row_count": len(frame),
                "key_uniqueness": "instrument",
                "logical_fingerprint": "0" * 64,
                "serialization_profile_id": "parquet-v1",
                "run_id": "00000000-0000-4000-8000-000000000000",
                "created_at": "1970-01-01T00:00:00+00:00",
                "quality_report_checksum_sha256": "0" * 64,
                "generation_id": "0" * 64,
                "manifest_digest_sha256": "0" * 64,
            }
            published = store.publish(
                manifest,
                frame,
                quality_decision=provider,
                previous_target_weights_generation_id=previous,
            )
            loaded, read_frame = store.read(published.name.removeprefix("generation="), str(day))
            pd.testing.assert_frame_equal(read_frame, frame)
            publications[model][str(day)] = {
                "generation_id": loaded["generation_id"],
                "manifest_digest_sha256": loaded["manifest_digest_sha256"],
                "weights_checksum_sha256": loaded["weights_checksum_sha256"],
            }
            previous = loaded["generation_id"]
    return {
        "kind": "annual_target_candidate_publication",
        "record_version": 1,
        "candidate_report_sha256": REPORT_SHA256,
        "target_artifact_sha256": TARGET_SHA256,
        "partition_count": sum(len(items) for items in publications.values()),
        "excluded_instruments": sorted(excluded_instruments),
        "publications": publications,
        "scope": "test-key diagnostic target weights; not independent pre-registration or quality approval",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-report", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--market-root", type=Path, required=True)
    parser.add_argument("--corporate-action-generation-id", required=True)
    parser.add_argument("--corporate-action-checksum-sha256", required=True)
    parser.add_argument("--quality-provider-json", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    events = BacktestMarketDatasetStore(args.market_root).read_frame(
        args.corporate_action_generation_id,
        args.corporate_action_checksum_sha256,
        dataset_type="corporate_action_events",
    )
    excluded = set(events.loc[
        events["event_type"].isin({
            "rights_issue_exclusion", "special_action_exclusion",
        }),
        "instrument",
    ])
    result = publish_candidates(
        report_path=args.candidate_report,
        output_root=args.output_root,
        provider_path=args.quality_provider_json,
        excluded_instruments=excluded,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "out": str(args.out),
        "partition_count": result["partition_count"],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
