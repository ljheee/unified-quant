#!/usr/bin/env python3
"""Run one frozen, auditable LightGBM validation campaign per dataset generation.

The resulting store is diagnostic evidence. It is not a signed model-selection
credential and does not authorize model promotion or a Research Chain run.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from uq.errors import ContractError
from uq.models.dataset_writer import DatasetWriter
from uq.models.lightgbm_selection import (
    DEFAULT_CANDIDATES, LightGBMSelectionFailed, select_lightgbm_candidate,
)
from uq.models.lightgbm_selection_store import LightGBMSelectionStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-store", type=Path, required=True)
    parser.add_argument("--dataset-name", required=True)
    parser.add_argument("--dataset-version", required=True)
    parser.add_argument("--generation-id", required=True)
    parser.add_argument("--selection-store", type=Path, required=True)
    parser.add_argument("--candidates-json", type=Path)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--threads", type=int, default=1)
    args = parser.parse_args(argv)
    candidates = DEFAULT_CANDIDATES
    if args.candidates_json is not None:
        try:
            candidates = json.loads(args.candidates_json.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ContractError("LightGBM candidate document is unreadable") from exc
        if not isinstance(candidates, list) or not all(isinstance(item, dict) for item in candidates):
            raise ContractError("LightGBM candidate document must contain an object array")
    dataset_manifest, dataset_frame = DatasetWriter(args.dataset_store).read(
        args.dataset_name, args.dataset_version, args.generation_id,
    )
    store = LightGBMSelectionStore(args.selection_store)
    reservation = store.reserve(
        dataset_manifest, candidates, seed=args.seed, thread_count=args.threads,
    )
    try:
        outcome = select_lightgbm_candidate(
            dataset_manifest=dataset_manifest, dataset_frame=dataset_frame,
            candidates=candidates, seed=args.seed, thread_count=args.threads,
        )
    except LightGBMSelectionFailed as exc:
        manifest = store.publish(reservation, exc)
        print(json.dumps({"status": "failed", "generation_id": manifest["generation_id"],
                          "reservation_id": reservation["reservation_id"]}))
        return 2
    manifest = store.publish(reservation, outcome)
    print(json.dumps({"status": "passed", "generation_id": manifest["generation_id"],
                      "reservation_id": reservation["reservation_id"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
