"""The canonical repair publisher is complete, idempotent, and preflight-only."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from scripts import publish_adjustment_repair as publisher
from uq.contracts.artifacts import QualityReportStore
from uq.contracts.canonical_v2 import (
    CanonicalV2Store,
    file_sha256_bytes,
    read_canonical_partition,
)
from uq.contracts.schema import load_schema
from uq.errors import ContractError
from uq.store.pit_store import CanonicalStore


TARGET = "600610.XSHG"
OTHER = "600000.XSHG"
DATES = (
    date(2023, 12, 29),
    date(2024, 1, 2),
    date(2024, 1, 3),
)


def _frame(session: date) -> pd.DataFrame:
    target_factor = 72.136 if session == DATES[0] else 79.35
    rows = []
    for instrument, factor, close in (
        (TARGET, target_factor, 9.51),
        (OTHER, 1.0, 10.0),
    ):
        rows.append({
            "instrument": instrument,
            "session_date": pd.Timestamp(session),
            "open": close - 0.1,
            "high": close + 0.2,
            "low": close - 0.3,
            "close": close,
            "volume": 100.0,
            "amount": close * 100.0,
            "status": "trading",
            "limit_up": close * 1.1,
            "limit_down": close * 0.9,
            "adj_factor": factor,
        })
    return pd.DataFrame(rows)


def _publish_source(root: Path, *, target_missing_on: date | None = None) -> None:
    schema = load_schema("config/schemas/bars_daily.v2.yaml")
    store = CanonicalStore(root)
    for session in DATES:
        frame = _frame(session)
        if session == target_missing_on:
            frame = frame.loc[frame.instrument.ne(TARGET)]
        store.publish(schema, session, frame, {"source": "test"}, {"tushare": "test"})


def _repair_document(tmp_path: Path) -> tuple[Path, Path]:
    evidence = tmp_path / "source-evidence.json"
    evidence.write_text('{"crosscheck":"passed"}\n', encoding="utf-8")
    document = tmp_path / "repair.json"
    document.write_text(json.dumps({
        "record_version": 1,
        "kind": "adjustment_segment_repair",
        "scope": "test 600610 relabel",
        "repairs": [{
            "repair_id": "600610-20240102-relabel",
            "instrument": TARGET,
            "baseline_session": DATES[0].isoformat(),
            "baseline_factor": 72.136,
            "start_date": DATES[1].isoformat(),
            "end_date": DATES[2].isoformat(),
            "expected_vendor_factor_at_start": 79.35,
            "replacement_factor_at_start": 72.136,
            "policy": "constant_scale_for_declared_segment",
            "coverage_policy": "require_one_valid_target_row_each_published_session",
            "rationale": "raw-price and issuer evidence exclude an economic event",
            "evidence": [{
                "path": evidence.name,
                "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                "purpose": "cross-source exclusion",
            }],
        }],
    }), encoding="utf-8")
    return document, evidence


def _run(
    tmp_path: Path,
    *,
    source: Path | None = None,
    output: Path | None = None,
    preflight_only: bool = False,
) -> dict:
    source = source or tmp_path / "source"
    output = output or tmp_path / "output"
    if not source.exists():
        _publish_source(source)
    document, _ = _repair_document(tmp_path)
    return publisher.publish_adjustment_repair(
        source_root=source,
        output_root=output,
        repair_document=document,
        operator="test-operator",
        approval_reference="test approval",
        project_root=tmp_path,
        preflight_only=preflight_only,
    )


def test_publisher_republishes_v1_inputs_as_complete_bound_v2_root(tmp_path):
    source = tmp_path / "source"
    output = tmp_path / "output"
    _publish_source(source)
    source_manifest = json.loads((
        source / "canonical/bars_daily/v2" / f"date={DATES[1]}" / "manifest.json"
    ).read_text(encoding="utf-8"))
    assert source_manifest["manifest_version"] == 1

    summary = _run(tmp_path, source=source, output=output)
    assert summary["published"] == len(DATES)
    assert summary["changed_rows"] == 2
    schema = load_schema("config/schemas/bars_daily.v2.yaml")
    for session in DATES:
        partition = output / "canonical/bars_daily/v2" / f"date={session.isoformat()}"
        manifest = json.loads((partition / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["manifest_version"] == 2
        frame = read_canonical_partition(output, schema, session)
        source_frame = _frame(session)
        expected_target = 72.136 if session >= DATES[1] else 72.136
        assert frame.loc[frame.instrument.eq(TARGET), "adj_factor"].item() == pytest.approx(expected_target)
        assert frame.loc[frame.instrument.eq(OTHER)].drop(columns="adj_factor").reset_index(drop=True).equals(
            source_frame.loc[source_frame.instrument.eq(OTHER)]
            .drop(columns="adj_factor").reset_index(drop=True)
        )
        assert manifest["lineage"]["reviewed_adjustment_repair"]["bindings"][0]["repair_id"] == (
            "600610-20240102-relabel"
        )
        assert manifest["lineage"]["reviewed_adjustment_repair"]["operator"] == "test-operator"
        assert manifest["lineage"]["reviewed_adjustment_repair"]["approval_reference"] == "test approval"
        QualityReportStore().read(
            output, manifest["generation_id"], binding_type="canonical_v2"
        )

    assert summary["partitions"][-1]["applied"][0]["original_adj_factor"] == pytest.approx(79.35)


def test_rerun_reuses_every_partition_and_rejects_binding_drift(tmp_path):
    first = _run(tmp_path)
    assert first["published"] == len(DATES)
    second = _run(tmp_path)
    assert second["published"] == 0
    assert second["reused"] == len(DATES)

    partition = tmp_path / "output/canonical/bars_daily/v2" / f"date={DATES[1]}"
    manifest_path = partition / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["code_fingerprint"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ContractError):
        _run(tmp_path)


def test_missing_target_late_in_window_is_refused_before_output(tmp_path):
    source = tmp_path / "source"
    output = tmp_path / "output"
    _publish_source(source, target_missing_on=DATES[-1])
    document, _ = _repair_document(tmp_path)
    with pytest.raises(ContractError, match="target must occur exactly once"):
        publisher.publish_adjustment_repair(
            source_root=source,
            output_root=output,
            repair_document=document,
            operator="test-operator",
            approval_reference="test approval",
            project_root=tmp_path,
        )
    assert not output.exists()


def test_preflight_only_reads_every_source_partition_without_creating_output(tmp_path):
    source = tmp_path / "source"
    output = tmp_path / "output"
    _publish_source(source)
    summary = _run(tmp_path, source=source, output=output, preflight_only=True)
    assert summary["preflight_only"] is True
    assert summary["published"] == 0
    assert summary["changed_rows"] == 0
    assert summary["reviewed_changed_rows"] == 2
    assert not output.exists()
