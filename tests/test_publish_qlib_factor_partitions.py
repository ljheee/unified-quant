"""Canonical-v2 governance must be checked before Qlib factor computation."""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

import pandas as pd
import pytest

import tests.test_build_label_sets as label_fixtures
from tests.test_build_label_sets import _publish_bars
from uq.errors import ContractError
from uq.factors.store import read_factor_partition


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "publish_qlib_factor_partitions", ROOT / "scripts/publish_qlib_factor_partitions.py"
)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def test_qlib_publisher_refuses_missing_v2_quality_report_before_compute(tmp_path, monkeypatch):
    bars_root = tmp_path / "bars"
    _publish_bars(bars_root)
    first = bars_root / "canonical/bars_daily/v2/date=2026-01-05/manifest.json"
    manifest = json.loads(first.read_text(encoding="utf-8"))
    shutil.rmtree(bars_root / "reports/canonical_v2" / manifest["generation_id"])

    def compute_must_not_start(*args, **kwargs):
        pytest.fail("Qlib computation started without verifying the v2 quality report")

    monkeypatch.setattr(module.QlibFactorAdapter, "compute", compute_must_not_start)
    with pytest.raises(ContractError, match="missing quality report"):
        module.main([
            "--bars-root", str(bars_root),
            "--factor-root", str(tmp_path / "factors"),
            "--factor-set", "alpha158", "--factor-version", "2.0.0",
            "--start", "2026-01-05", "--end", "2026-01-20",
            "--input-visibility", "session_close",
        ])
    assert not (tmp_path / "factors").exists()


def test_qlib_publisher_groups_computed_rows_by_session_without_changing_partitions(
    tmp_path, monkeypatch,
):
    pytest.importorskip("qlib")
    dates = pd.bdate_range("2026-01-05", periods=62)
    monkeypatch.setattr(label_fixtures, "DATES", dates)
    bars_root = tmp_path / "bars"
    _publish_bars(bars_root)

    def fake_compute(adapter, panel, *, instruments, start_date, end_date):
        assert instruments == sorted(panel["instrument"].unique())
        assert start_date == dates[0].date().isoformat()
        assert end_date == dates[-1].date().isoformat()
        result = panel[["instrument", "datetime"]].copy()
        values = pd.DataFrame(1.0, index=result.index, columns=adapter.factor_names)
        result = pd.concat([result, values], axis=1)
        return result.sort_values(["datetime", "instrument"], ascending=False).reset_index(drop=True)

    monkeypatch.setattr(module.QlibFactorAdapter, "compute", fake_compute)
    factor_root = tmp_path / "factors"
    report_path = tmp_path / "publish-report.json"
    assert module.main([
        "--bars-root", str(bars_root), "--factor-root", str(factor_root),
        "--factor-set", "alpha158", "--factor-version", "2.0.0",
        "--start", dates[0].date().isoformat(),
        "--end", dates[-1].date().isoformat(),
        "--input-visibility", "session_close", "--out", str(report_path),
    ]) == 0

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "published"
    assert report["panel"]["rows"] == 124
    assert [row["session"] for row in report["published"]] == [
        day.date().isoformat() for day in dates[60:]
    ]
    assert len([row for row in report["skipped"]
                if row["reason"] == "warmup_insufficient_history"]) == 60
    for row in report["published"]:
        partition = (
            factor_root / "factors/dataset=bars_daily/schema_version=v2"
            / "factor_set=alpha158/factor_version=2.0.0" / f"date={row['session']}"
        )
        frame = read_factor_partition(partition)
        assert sorted(frame["instrument"].tolist()) == sorted(label_fixtures.INSTRUMENTS)
        assert frame["datetime"].dt.strftime("%Y-%m-%d").unique().tolist() == [row["session"]]
