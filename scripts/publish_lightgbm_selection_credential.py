#!/usr/bin/env python3
"""Publish an externally signed LightGBM selection review for one dataset generation.

The decision JSON must come from the independent reviewer role. This script
never creates a decision or reads a private signing key.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from uq.errors import ContractError
from uq.models.lightgbm_selection_store import LightGBMSelectionStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selection-store", type=Path, required=True)
    parser.add_argument("--dataset-generation", required=True)
    parser.add_argument("--external-decision-json", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        decision = json.loads(args.external_decision_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError("LightGBM selection external decision is unreadable") from exc
    if not isinstance(decision, dict):
        raise ContractError("LightGBM selection external decision must be an object")
    credential = LightGBMSelectionStore(args.selection_store).publish_credential(
        args.dataset_generation, decision,
    )
    print(json.dumps({"credential_generation_id": credential["generation_id"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
