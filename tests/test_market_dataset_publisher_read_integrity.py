"""A paper market binding is only useful when its owning manifest is verified."""

from __future__ import annotations

import json
import hashlib
from datetime import date
from pathlib import Path

import pytest
import pandas as pd

from uq.errors import ContractError
from uq.execution.market_dataset_publisher import MarketDatasetPublisher, sha256_json
from uq.execution.market_source import PublishedPaperMarketData


DAY = date(2026, 1, 5)
FAMILY = "trading_calendar_snapshot_v1"


def _published(tmp_path: Path) -> tuple[MarketDatasetPublisher, Path]:
    store = MarketDatasetPublisher(tmp_path / "market")
    store.publish_calendar_snapshot(
        partition_date=DAY, window_start=DAY, window_end=DAY,
        sessions=[DAY], primary_source="source-a", independent_source="source-b",
    )
    return store, store.root / FAMILY / DAY.isoformat()


def test_market_manifest_read_rejects_tampered_digest_and_generation(tmp_path: Path) -> None:
    store, directory = _published(tmp_path)
    path = directory / "manifest.json"
    original = json.loads(path.read_text(encoding="utf-8"))
    tampered = dict(original, primary_source="source-c")
    path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ContractError, match="manifest digest mismatch"):
        store.read_manifest(FAMILY, DAY)

    tampered = dict(original, generation_id="f" * 64)
    tampered["manifest_digest_sha256"] = sha256_json({
        key: value for key, value in tampered.items()
        if key != "manifest_digest_sha256"
    })
    path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ContractError, match="generation mismatch"):
        store.read_manifest(FAMILY, DAY)


def test_market_partition_read_rejects_link_inside_store(tmp_path: Path) -> None:
    store, directory = _published(tmp_path)
    real = directory.rename(store.root / FAMILY / "real")
    directory.symlink_to(real, target_is_directory=True)
    with pytest.raises(ContractError, match="symbolic links are forbidden"):
        store.read_partition_frame(FAMILY, DAY)


def test_calendar_payload_must_match_bound_sessions(tmp_path: Path) -> None:
    store, directory = _published(tmp_path)
    path = directory / "manifest.json"
    data_path = directory / "data.parquet"
    pd.DataFrame({"session_date": ["2026-01-06"]}).to_parquet(data_path, index=False)
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["data_checksum_sha256"] = hashlib.sha256(data_path.read_bytes()).hexdigest()
    manifest["manifest_digest_sha256"] = sha256_json({
        key: value for key, value in manifest.items()
        if key != "manifest_digest_sha256"
    })
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ContractError, match="session dates mismatch"):
        store.read_partition_frame(FAMILY, DAY)
    source = PublishedPaperMarketData(store, window_start=DAY, window_end=DAY)
    with pytest.raises(ContractError, match="session dates mismatch"):
        source.sessions()


def test_market_store_root_spelled_through_link_is_supported(tmp_path: Path) -> None:
    store, _directory = _published(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(store.root, target_is_directory=True)
    manifest, frame = MarketDatasetPublisher(alias).read_partition_frame(FAMILY, DAY)
    assert manifest["generation_id"] == store.read_manifest(FAMILY, DAY)["generation_id"]
    assert frame["session_date"].tolist() == [DAY.isoformat()]
