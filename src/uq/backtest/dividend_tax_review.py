"""Versioned issuer-document binding for domestic-individual tax inputs.

The review supplies economic amounts; vendor after-tax cash is never inverted
to guess gross income. This reader verifies the declared files and immutable
market panel. It does not independently approve the reviewer's judgement.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from ..contracts.gate_contracts import validate_contract
from ..contracts.paths import reject_symlinks_within
from ..errors import ContractError
from ..research_chain.owning_contracts import BacktestMarketDatasetStore
from .corporate_actions import ACTION_EVENT_COLUMNS


def _canonical_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ContractError("tax review contains an invalid date") from exc
    if parsed.isoformat() != value:
        raise ContractError("tax review date must be canonical")
    return parsed


def _nonnegative(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(f"tax review {label} must be numeric")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ContractError(f"tax review {label} must be finite and nonnegative")
    return result


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {value}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate tax review JSON key: {key}")
        result[key] = value
    return result


def load_domestic_individual_tax_review(
    market_root: Path | str, review_path: Path | str,
) -> dict[str, Any]:
    """Return complete per-event amounts after verifying panel and source bytes.

    This is a diagnostic input boundary until a new account/result version
    consumes and reconciles the amounts. A review reference is a provenance
    label, not an independent signature or market-data quality credential.
    """
    path = Path(review_path)
    review_root = path.parent
    if review_root.is_symlink():
        raise ContractError("tax review directory cannot be a symbolic link")
    reject_symlinks_within(review_root, path, label="tax review")
    try:
        review_bytes = path.read_bytes()
        document = json.loads(
            review_bytes.decode("utf-8"), parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_object,
        )
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError("tax review document is unavailable or malformed") from exc
    validate_contract("corporate_action_tax_review.v1.json", document)
    start = _canonical_date(document["window_start"])
    end = _canonical_date(document["window_end"])
    if end < start or not document["source_approval_ref"].strip():
        raise ContractError("tax review window or source reference is invalid")

    store = BacktestMarketDatasetStore(market_root)
    generation = document["event_panel_generation_id"]
    checksum = document["event_panel_checksum_sha256"]
    manifest = store.read_manifest_by(generation, dataset_type="corporate_action_events")
    if manifest["window_start"] != start.isoformat() or manifest["window_end"] != end.isoformat():
        raise ContractError("tax review and event panel window disagree")
    panel = store.read_frame(
        generation, checksum, dataset_type="corporate_action_events",
        required_columns=set(ACTION_EVENT_COLUMNS),
    )
    if panel.columns.tolist() != ACTION_EVENT_COLUMNS:
        raise ContractError("tax review event panel schema differs")
    dividend_rows = panel.loc[panel["event_type"].eq("dividend")]
    if dividend_rows["event_id"].duplicated().any():
        raise ContractError("tax review event panel has duplicate dividends")
    panel_events = {row["event_id"]: row for row in dividend_rows.to_dict(orient="records")}
    reviewed: dict[str, dict[str, Any]] = {}
    for decision in document["decisions"]:
        event_id = decision["event_id"]
        event = panel_events.get(event_id)
        if event is None or event_id in reviewed:
            raise ContractError("tax review has an unknown or duplicate event")
        if any(decision[key] != event[key] for key in ("instrument", "record_date", "ex_date")):
            raise ContractError("tax review event identity or dates differ from the panel")
        recorded = _canonical_date(decision["record_date"])
        ex_date = _canonical_date(decision["ex_date"])
        notice = _canonical_date(decision["issuer_notice_date"])
        if notice > recorded or not recorded < ex_date:
            raise ContractError("tax review issuer notice is too late for record-date entitlement")
        gross = _nonnegative(decision["gross_cash_per_share"], "gross cash")
        bonus = _nonnegative(decision["bonus_shares_per_share"], "bonus shares")
        face = _nonnegative(decision["bonus_face_value_cny"], "bonus face value")
        after_tax = _nonnegative(event["cash_div_after_tax"], "panel after-tax cash")
        stock_total = _nonnegative(event["stock_div_per_share"], "panel stock total")
        if (gross + 1e-12 < after_tax or bonus > stock_total + 1e-12
                or (bonus > 0) != (face > 0)):
            raise ContractError("tax review income differs from panel or lacks bonus face value")
        relative_name = decision["source_document_path"]
        relative = PurePosixPath(relative_name)
        if (relative.is_absolute() or ".." in relative.parts or relative_name in {".", ""}
                or relative.as_posix() != relative_name):
            raise ContractError("tax review issuer document path is invalid")
        source_path = review_root / relative_name
        reject_symlinks_within(review_root, source_path, label="tax review issuer document")
        try:
            actual_digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
        except OSError as exc:
            raise ContractError("tax review issuer document is unavailable") from exc
        if actual_digest != decision["source_document_sha256"]:
            raise ContractError("tax review issuer document checksum mismatch")
        reviewed[event_id] = {
            "event_id": event_id, "instrument": event["instrument"],
            "record_date": event["record_date"], "ex_date": event["ex_date"],
            "gross_cash_per_share": gross, "bonus_shares_per_share": bonus,
            "bonus_face_value_cny": face,
            "issuer_notice_date": decision["issuer_notice_date"],
            "source_document_sha256": actual_digest,
        }
    if set(reviewed) != set(panel_events):
        raise ContractError("tax review must cover every dividend in the bound panel")
    return {
        "review_version": 1, "account_class": document["account_class"],
        "review_sha256": hashlib.sha256(review_bytes).hexdigest(),
        "source_approval_ref": document["source_approval_ref"],
        "event_panel_generation_id": generation,
        "event_panel_checksum_sha256": checksum,
        "window_start": start.isoformat(), "window_end": end.isoformat(),
        "events": reviewed,
    }
