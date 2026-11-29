"""Reviewed segment repairs stay narrow, source-bound, and fail closed."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from uq.errors import ContractError
from uq.market.adjustment_repair import (
    apply_segment_repairs,
    load_segment_repairs,
    validate_baseline_factors,
    validate_only_reviewed_rows_changed,
    validate_repair_coverage,
)


TARGET = "600610.XSHG"
OTHER = "600000.XSHG"
BASELINE = date(2023, 12, 29)
START = date(2024, 1, 2)
END = date(2024, 1, 3)


def _frame(session: date, target_factor: float = 79.35) -> pd.DataFrame:
    return pd.DataFrame([
        {
            "instrument": TARGET,
            "session_date": pd.Timestamp(session),
            "open": 9.4,
            "high": 9.7,
            "low": 9.3,
            "close": 9.51,
            "volume": 100.0,
            "amount": 951.0,
            "status": "trading",
            "limit_up": 10.33,
            "limit_down": 8.45,
            "adj_factor": target_factor,
        },
        {
            "instrument": OTHER,
            "session_date": pd.Timestamp(session),
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "volume": 100.0,
            "amount": 1000.0,
            "status": "trading",
            "limit_up": 11.0,
            "limit_down": 9.0,
            "adj_factor": 1.0,
        },
    ])


def _document(
    tmp_path: Path,
    *,
    expected_vendor: float = 79.35,
    replacement: float = 72.136,
    start: str = START.isoformat(),
    baseline: str = BASELINE.isoformat(),
    repairs: list[dict] | None = None,
) -> Path:
    evidence = tmp_path / "evidence.json"
    evidence.write_text('{"finding":"vendor relabeling"}\n', encoding="utf-8")
    item = {
        "repair_id": "600610-20240102-relabel",
        "instrument": TARGET,
        "baseline_session": baseline,
        "baseline_factor": 72.136,
        "start_date": start,
        "end_date": END.isoformat(),
        "expected_vendor_factor_at_start": expected_vendor,
        "replacement_factor_at_start": replacement,
        "policy": "constant_scale_for_declared_segment",
        "coverage_policy": "require_one_valid_target_row_each_published_session",
        "rationale": "cross-source evidence excludes a corporate action",
        "evidence": [{
            "path": evidence.name,
            "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
            "purpose": "cross-source finding",
        }],
    }
    path = tmp_path / "repair.json"
    path.write_text(
        json.dumps({
            "record_version": 1,
            "kind": "adjustment_segment_repair",
            "scope": "test",
            "repairs": repairs if repairs is not None else [item],
        }),
        encoding="utf-8",
    )
    return path


def test_repair_changes_only_target_factor_inside_the_declared_segment(tmp_path):
    repair = load_segment_repairs(_document(tmp_path), project_root=tmp_path)[0]
    original = _frame(START)
    repaired, applied = apply_segment_repairs(original, START, [repair])

    assert repaired.loc[repaired.instrument.eq(TARGET), "adj_factor"].item() == pytest.approx(72.136)
    assert repaired.loc[repaired.instrument.eq(OTHER), "adj_factor"].item() == 1.0
    assert original.loc[original.instrument.eq(TARGET), "adj_factor"].item() == pytest.approx(79.35)
    assert applied == [{
        "repair_id": "600610-20240102-relabel",
        "instrument": TARGET,
        "session_date": START.isoformat(),
        "original_adj_factor": 79.35,
        "replacement_adj_factor": pytest.approx(72.136),
        "scale": pytest.approx(72.136 / 79.35),
    }]
    validate_only_reviewed_rows_changed(original, repaired, START, [repair])


def test_boundary_check_rejects_a_change_to_a_raw_price(tmp_path):
    repair = load_segment_repairs(_document(tmp_path), project_root=tmp_path)[0]
    original = _frame(START)
    repaired, _ = apply_segment_repairs(original, START, [repair])
    repaired.loc[repaired.instrument.eq(TARGET), "close"] = 99.0

    with pytest.raises(ContractError, match="field other than adj_factor"):
        validate_only_reviewed_rows_changed(original, repaired, START, [repair])


def test_boundary_check_rejects_a_change_outside_the_segment(tmp_path):
    repair = load_segment_repairs(_document(tmp_path), project_root=tmp_path)[0]
    original = _frame(BASELINE, target_factor=72.136)
    repaired = original.copy(deep=True)
    repaired.loc[repaired.instrument.eq(TARGET), "adj_factor"] = 72.0

    with pytest.raises(ContractError, match="non-target canonical row"):
        validate_only_reviewed_rows_changed(original, repaired, BASELINE, [repair])


def test_loader_refuses_evidence_drift_and_a_repair_without_a_change(tmp_path):
    document = _document(tmp_path)
    (tmp_path / "evidence.json").write_text('{"finding":"changed"}\n', encoding="utf-8")
    with pytest.raises(ContractError, match="evidence checksum changed"):
        load_segment_repairs(document, project_root=tmp_path)

    unchanged = _document(tmp_path, expected_vendor=72.136, replacement=72.136)
    with pytest.raises(ContractError, match="does not change the vendor factor"):
        load_segment_repairs(unchanged, project_root=tmp_path)


def test_coverage_requires_the_immediate_baseline_and_target_on_every_segment_day(tmp_path):
    repair = load_segment_repairs(_document(tmp_path), project_root=tmp_path)[0]
    late_baseline = {
        BASELINE: _frame(BASELINE, target_factor=72.136),
        date(2023, 12, 30): _frame(date(2023, 12, 30), target_factor=72.136),
        START: _frame(START),
        END: _frame(END),
    }
    with pytest.raises(ContractError, match="immediately preceding published session"):
        validate_repair_coverage(late_baseline, [repair])

    missing_target = _frame(END)
    missing_target = missing_target.loc[missing_target.instrument.ne(TARGET)]
    with pytest.raises(ContractError, match="exactly one target row"):
        validate_repair_coverage({
            BASELINE: _frame(BASELINE, target_factor=72.136),
            START: _frame(START),
            END: missing_target,
        }, [repair])


def test_baseline_factor_drift_is_refused(tmp_path):
    repair = load_segment_repairs(_document(tmp_path), project_root=tmp_path)[0]
    with pytest.raises(ContractError, match="baseline factor changed"):
        validate_baseline_factors(
            {BASELINE: _frame(BASELINE, target_factor=72.137)},
            [repair],
        )
