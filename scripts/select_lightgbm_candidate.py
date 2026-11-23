#!/usr/bin/env python3
"""Run the bounded LightGBM candidate selector on a verified model dataset."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import pandas as pd

from uq.models.dataset_writer import DatasetWriter
from uq.errors import ContractError
from uq.models.lightgbm_selection import (
    DEFAULT_CANDIDATES,
    LightGBMSelectionFailed,
    receipt_json,
    select_lightgbm_candidate,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-store", required=True, type=Path, help="root containing the governed datasets/ store")
    parser.add_argument("--dataset-name", required=True)
    parser.add_argument("--dataset-version", required=True)
    parser.add_argument("--generation-id", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--candidates-json", type=Path, help="optional JSON array of one to three parameter objects")
    args = parser.parse_args()
    if args.output_dir.exists() or args.output_dir.is_symlink():
        raise ContractError("LightGBM selection output directory must be new")

    manifest, frame = DatasetWriter(args.dataset_store).read(
        args.dataset_name, args.dataset_version, args.generation_id
    )
    candidates = DEFAULT_CANDIDATES
    if args.candidates_json:
        candidates = json.loads(args.candidates_json.read_text(encoding="utf-8"))
        if not isinstance(candidates, list) or not all(isinstance(item, dict) for item in candidates):
            parser.error("--candidates-json must contain a JSON array of parameter objects")
    try:
        args.output_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise ContractError("LightGBM selection output directory must be new") from exc
    try:
        result = select_lightgbm_candidate(
            dataset_manifest=manifest,
            dataset_frame=frame,
            candidates=candidates,
            seed=args.seed,
            thread_count=args.threads,
        )
    except LightGBMSelectionFailed as exc:
        (args.output_dir / "selection-receipt.json").write_text(
            receipt_json(exc.receipt), encoding="utf-8"
        )
        raise
    model_path = args.output_dir / "model.txt"
    prediction_path = args.output_dir / "test-predictions.parquet"
    model_path.write_bytes(result.model_text)
    result.test_predictions.to_parquet(prediction_path, index=False)
    if hashlib.sha256(model_path.read_bytes()).hexdigest() != result.receipt["model_sha256"]:
        raise ContractError("LightGBM selection model readback checksum mismatch")
    restored = pd.read_parquet(prediction_path)
    prediction_hash = hashlib.sha256(
        restored.to_csv(index=False, float_format="%.17g").encode("utf-8")
    ).hexdigest()
    if (len(restored) != result.receipt["test_prediction_rows"]
            or list(restored.columns) != ["instrument", "datetime", "score"]
            or prediction_hash != result.receipt["test_prediction_sha256"]):
        raise ContractError("LightGBM selection prediction readback mismatch")
    (args.output_dir / "selection-receipt.json").write_text(
        receipt_json(result.receipt), encoding="utf-8"
    )
    print(args.output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
