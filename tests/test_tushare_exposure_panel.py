from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from uq.contracts.canonical_v2 import file_sha256_bytes
from uq.contracts.gate_contracts import sha256_bytes, sha256_json
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError
from uq.models.tushare_exposure_panel import (
    _derive_missing_free_float_turnover,
    _validate_industry_intervals,
    build_tushare_industry_exposure_panel,
)


def _calendar_partition(root: Path, day: date) -> None:
    directory = root / "canonical" / "bars_daily" / "v2" / f"date={day.isoformat()}"
    directory.mkdir(parents=True)
    frame = pd.DataFrame({
        "instrument": ["000001.XSHE"],
        "session_date": [pd.Timestamp(day)],
        "close": [10.0],
    })
    path = directory / "data.parquet"
    frame.to_parquet(path, index=False)
    checksum = file_sha256_bytes(path.read_bytes())
    manifest = {
        "manifest_version": 1,
        "dataset": "bars_daily",
        "schema_version": "v2",
        "partition_date": day.isoformat(),
        "row_count": len(frame),
        "columns": frame.columns.tolist(),
        "dtypes": {key: str(value) for key, value in frame.dtypes.items()},
        "data_checksum_sha256": checksum,
        "schema_checksum_sha256": "a" * 64,
        "code_fingerprint": "b" * 64,
        "run_id": "00000000-0000-4000-8000-000000000001",
        "created_at": "2024-01-03T00:00:00+00:00",
        "lineage": {},
        "source_versions": {},
        "quality_report_checksum": "",
        "raw_artifacts": {},
    }
    generation = sha256_json(manifest)
    manifest["generation_id"] = generation
    manifest["trust_anchor_sha256"] = sha256_bytes(generation.encode("ascii"))
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _daily_basic(day: str) -> pd.DataFrame:
    return pd.DataFrame({
        "ts_code": ["000001.SZ", "600000.SH", "300001.SZ", "600001.SH"],
        "trade_date": [day] * 4,
        "total_mv": [1000.0, 2000.0, 3000.0, 0.0],
        "turnover_rate_f": [1.5, None, 3.5, 4.5],
        "turnover_rate": [3.0, 1.25, 3.5, 4.5],
        "total_share": [300.0, 300.0, 300.0, 300.0],
        "float_share": [200.0, 200.0, 200.0, 200.0],
        "free_share": [100.0, 100.0, 200.0, 100.0],
    })


def _industry_store(root: Path) -> None:
    store = TushareDependencyStore(root)
    fetched = datetime(2026, 10, 31, tzinfo=timezone.utc)
    store.publish(
        "index_classify",
        query={"level": "L3", "src": "SW2021"},
        source_fetched_at=fetched,
        frame=pd.DataFrame({
            "index_code": ["850101.SI", "850102.SI"],
            "industry_name": ["银行", "软件开发"],
            "level": ["L3", "L3"],
        }),
    )
    rows = pd.DataFrame({
        "ts_code": ["000001.SZ", "600000.SH", "T00018.SH"],
        "l1_code": ["801010.SI", "801020.SI", "801010.SI"],
        "l1_name": ["金融", "信息技术", "金融"],
        "l2_code": ["801011.SI", "801021.SI", "801011.SI"],
        "l2_name": ["银行", "软件", "银行"],
        "l3_code": ["850101.SI", "850102.SI", "850101.SI"],
        "l3_name": ["银行", "软件开发", "银行"],
        "name": ["平安银行", "浦发银行", "指数代码"],
        "in_date": ["20200101", "20200101", "20200101"],
        "out_date": ["", "", ""],
        "is_new": ["Y", "Y", "Y"],
    })
    for industry_code in ("850101.SI", "850102.SI"):
        for is_new in ("Y", "N"):
            selected = rows.loc[rows["l3_code"].eq(industry_code)].copy()
            selected["is_new"] = is_new
            store.publish(
                "index_member_all",
                query={"l3_code": industry_code, "is_new": is_new},
                source_fetched_at=fetched,
                frame=selected,
            )


def test_builds_prior_session_three_control_panel_with_industry_intervals(
    tmp_path: Path,
) -> None:
    bars_root = tmp_path / "bars"
    source_root = tmp_path / "source"
    days = (date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4))
    for day in days:
        _calendar_partition(bars_root, day)
    dependencies = TushareDependencyStore(source_root)
    fetched = datetime(2026, 10, 31, tzinfo=timezone.utc)
    for day in days[:2]:
        source_day = day.strftime("%Y%m%d")
        dependencies.publish(
            "daily_basic",
            query={"trade_date": source_day},
            source_fetched_at=fetched,
            frame=_daily_basic(source_day),
        )
    _industry_store(source_root)

    bundle = build_tushare_industry_exposure_panel(
        source_root=source_root,
        bars_root=bars_root,
        start_date=days[1],
        end_date=days[2],
    )

    assert bundle.manifest["sessions"] == 2
    assert bundle.manifest["rows"] == 4
    assert bundle.manifest["panel_instruments"] == 2
    assert bundle.manifest["missing_or_invalid_basic_rows"] == 2
    assert bundle.manifest["derived_turnover_rate_f_rows"] == 2
    assert len(bundle.manifest["derived_turnover_rate_f_keys"]) == 2
    assert bundle.manifest["missing_industry_rows"] == 2
    assert bundle.manifest["unmappable_industry_rows"] == 2
    assert bundle.manifest["unmappable_industry_provider_codes"] == ["T00018.SH"]
    assert bundle.manifest["strict_pit_eligible"] is False
    frame = bundle.exposures.set_index(["datetime", "instrument"])
    assert set(frame.index.get_level_values("datetime")) == {
        "2024-01-03", "2024-01-04",
    }
    assert frame.loc[("2024-01-03", "000001.XSHE"), "industry"] == "银行"
    assert frame.loc[("2024-01-03", "600000.XSHG"), "industry"] == "软件开发"
    assert frame.loc[("2024-01-03", "600000.XSHG"), "liquidity"] == pytest.approx(2.5)
    assert frame.loc[
        ("2024-01-03", "000001.XSHE"), "market_cap"
    ] == pytest.approx(10_000_000.0)
    assert frame.loc[("2024-01-03", "000001.XSHE"), "available_at"] == (
        "2024-01-03T01:00:00+00:00"
    )


def test_free_float_turnover_derivation_rejects_invalid_share_order() -> None:
    frame = pd.DataFrame({
        "turnover_rate_f": [None, None, None],
        "turnover_rate": [1.0, 1.0, 1.0],
        "total_share": [100.0, 100.0, 100.0],
        "float_share": [80.0, 80.0, 80.0],
        "free_share": [40.0, 90.0, 0.0],
    })
    liquidity, derived = _derive_missing_free_float_turnover(frame)
    assert derived.tolist() == [True, False, False]
    assert liquidity.iloc[0] == pytest.approx(2.0)
    assert liquidity.iloc[1:].isna().all()


def test_overlapping_industry_intervals_fail_closed() -> None:
    frame = pd.DataFrame([
        {
            "instrument": "000001.XSHE", "industry": "银行",
            "l3_code": "850101.SI", "in_date": "2020-01-01",
            "out_date": "2024-01-03",
            "member_snapshot_generation_id": "a" * 64,
        },
        {
            "instrument": "000001.XSHE", "industry": "软件开发",
            "l3_code": "850102.SI", "in_date": "2024-01-03",
            "out_date": "",
            "member_snapshot_generation_id": "b" * 64,
        },
    ])
    with pytest.raises(ContractError, match="overlapping industry intervals"):
        _validate_industry_intervals(frame)
