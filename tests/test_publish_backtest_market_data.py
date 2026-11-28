"""The three window-level market inputs `backtest_config.v1` binds.

`BacktestMarketDatasetStore.read_frame` had a reader without a writer until
`scripts/publish_backtest_market_data.py`, so a real run could not supply the
calendar, suspension or corporate-action input.  These tests drive the real
store publisher and the real script against governed-shaped fixtures, then prove
the published frames are readable through `read_frame` with the very binding the
backtest stage uses.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from uq.contracts.canonical_v2 import file_sha256_bytes
from uq.contracts.gate_contracts import sha256_json
from uq.errors import ContractError
from uq.research_chain.owning_contracts import BacktestMarketDatasetStore

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "publish_backtest_market_data.py"
SESSIONS = [dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7)]


def _canonical_bars(root: Path, sessions: list[dt.date]) -> None:
    """Publish real v1-manifest partitions of the bars_daily.v2 schema."""
    for session in sessions:
        frame = pd.DataFrame(
            [
                {"instrument": "600000.XSHG", "session_date": session,
                 "open": 10.0, "high": 10.5, "low": 9.5, "close": 10.0,
                 "volume": 1000.0, "amount": 10000.0, "status": "trading"},
                # one suspended and one delisted name, so the suspension frame has
                # real rows rather than only the all-trading fallback
                {"instrument": "000001.XSHE", "session_date": session,
                 "open": 20.0, "high": 20.5, "low": 19.5, "close": 20.0,
                 "volume": 2000.0, "amount": 40000.0, "status": "suspended"},
                {"instrument": "600519.XSHG", "session_date": session,
                 "open": 30.0, "high": 30.5, "low": 29.5, "close": 30.0,
                 "volume": 3000.0, "amount": 90000.0, "status": "delisted"},
            ]
        )
        _publish_canonical_bars(root, session, frame)


def _publish_canonical_bars(root: Path, session: dt.date, frame: pd.DataFrame) -> None:
    from uq.contracts.schema import load_schema
    from uq.store.pit_store import CanonicalStore

    schema = load_schema(ROOT / "config/schemas/bars_daily.v2.yaml")
    frame = frame.copy()
    frame["session_date"] = pd.to_datetime(frame["session_date"])
    for name in ("limit_up", "limit_down", "adj_factor"):
        if name not in frame:
            frame[name] = pd.Series([float("nan")] * len(frame), dtype="float64")
    CanonicalStore(root).publish(
        schema, session, frame, lineage={}, source_versions={}, quality_checksum="",
    )


def _reseal_canonical_bars(root: Path, session: dt.date) -> None:
    """Keep a deliberately changed test partition internally consistent."""
    from uq.contracts.manifest import anchor_generation_id, sha256_json

    directory = root / "canonical" / "bars_daily" / "v2" / f"date={session.isoformat()}"
    data_path = directory / "data.parquet"
    manifest_path = directory / "manifest.json"
    frame = pd.read_parquet(data_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["data_checksum_sha256"] = file_sha256_bytes(data_path.read_bytes())
    manifest["row_count"] = len(frame)
    manifest["columns"] = list(frame.columns)
    manifest["dtypes"] = {name: str(dtype) for name, dtype in frame.dtypes.items()}
    manifest.pop("generation_id")
    manifest.pop("trust_anchor_sha256")
    manifest["generation_id"] = sha256_json(manifest)
    manifest["trust_anchor_sha256"] = anchor_generation_id(manifest["generation_id"])
    manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")


def _dividend_store(root: Path, announcement: dt.date) -> None:
    """Publish one dividend disclosure partition through its own store publisher.

    Hand-writing the manifest would fork the contract; `DividendEventStore.publish`
    owns `dividend_event_partition.v1` and derives the generation id, so the fixture
    stays the shape the production publisher really reads.
    """
    from uq.contracts.dividend_events import EVENT_COLUMNS, DividendEventStore

    frame = pd.DataFrame(
        [
            {"ts_code": "600000.SH", "end_date": "2025-12-31",
             "div_proc": "实施", "ex_date": "2026-01-06", "cash_div_tax": 0.02,
             "stk_div": 0.0, "record_date": "2026-01-07", "cash_div": 0.0,
             "stk_bo_rate": 0.0, "stk_co_rate": 0.0,
             "ann_date": announcement.isoformat(),
             "imp_ann_date": announcement.isoformat(), "pay_date": None,
             "div_listdate": None},
            {"ts_code": "600519.SH", "end_date": "2025-12-31",
             "div_proc": "实施", "ex_date": "2026-01-09", "cash_div_tax": 0.05,
             "stk_div": 0.0, "record_date": "2026-01-12", "cash_div": 0.0,
             "stk_bo_rate": 0.0, "stk_co_rate": 0.0,
             "ann_date": announcement.isoformat(),
             "imp_ann_date": announcement.isoformat(), "pay_date": None,
             "div_listdate": None},
            # announced but not yet implemented: the window must not widen to it
            {"ts_code": "000001.SZ", "end_date": "2025-12-31",
             "div_proc": "预案", "ex_date": "2026-01-08", "cash_div_tax": 0.01,
             "stk_div": 0.0, "record_date": "2026-01-11", "cash_div": 0.0,
             "stk_bo_rate": 0.0, "stk_co_rate": 0.0,
             "ann_date": announcement.isoformat(),
             "imp_ann_date": announcement.isoformat(), "pay_date": None,
             "div_listdate": None},
        ]
    )
    # The fixture must carry exactly the contract's raw columns, so a drift in
    # this file cannot silently teach the publisher a different shape.
    expected = set(EVENT_COLUMNS) - {"record_id", "instrument"} | {"ts_code"}
    assert set(frame.columns) == expected
    DividendEventStore(root).publish(
        ann_date=announcement,
        source="tushare:dividend",
        source_fetched_at=dt.datetime(2026, 1, 3, 9, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        frame=frame,
    )


def _run(data_root: Path, dividend_root: Path, *, start: dt.date, end: dt.date) -> dict:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--data-root", str(data_root),
         "--dividend-root", str(dividend_root),
         "--start", start.isoformat(), "--end", end.isoformat()],
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def test_publishes_all_three_families_readable_through_the_store(tmp_path: Path) -> None:
    _canonical_bars(tmp_path, SESSIONS)
    _dividend_store(tmp_path / "dividend-store", dt.date(2026, 1, 2))
    report = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[-1])

    store = BacktestMarketDatasetStore(tmp_path)
    calendar = store.read_frame(
        report["bindings"]["calendar_binding"]["generation_id"],
        report["bindings"]["calendar_binding"]["checksum_sha256"],
        dataset_type="calendar", required_columns={"date"},
    )
    assert sorted(calendar["date"].astype(str)) == [d.isoformat() for d in SESSIONS]

    suspension = store.read_frame(
        report["bindings"]["suspension_binding"]["dataset_generation_id"],
        report["bindings"]["suspension_binding"]["data_checksum_sha256"],
        dataset_type="suspension", required_columns={"date", "instrument", "suspended"},
    )
    suspended = suspension.loc[suspension["suspended"].astype(bool)]
    # every non-trading status, on every session, is recorded
    assert len(suspended) == 6
    assert set(suspended["instrument"]) == {"000001.XSHE", "600519.XSHG"}

    corporate = store.read_frame(
        report["bindings"]["corporate_action_binding"]["dataset_generation_id"],
        report["bindings"]["corporate_action_binding"]["data_checksum_sha256"],
        dataset_type="corporate_action", required_columns={"date", "instrument"},
    )
    # Only ex-dates inside the window survive: 600519's 2026-01-09 ex-date is after
    # the window, and the 预案 row is not implemented at all.
    assert set(corporate["date"]) == {"2026-01-06"}
    assert set(corporate["instrument"]) == {"600000.XSHG"}
    assert "000001.XSHE" not in set(corporate["instrument"])
    assert "2026-01-09" not in set(corporate["date"])


def test_provenance_records_the_primary_source_and_the_reconciliation_role(tmp_path: Path) -> None:
    _canonical_bars(tmp_path, SESSIONS)
    _dividend_store(tmp_path / "dividend-store", dt.date(2026, 1, 2))
    report = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[-1])

    store = BacktestMarketDatasetStore(tmp_path)
    manifest = store.read_manifest_by(
        report["bindings"]["suspension_binding"]["dataset_generation_id"], dataset_type="suspension"
    )
    assert manifest["sources"]["primary"] == "canonical_bars_daily_v2_status"
    assert manifest["sources"]["reconciliation"] == "tushare_suspend_d"
    assert manifest["producer"] == "scripts/publish_backtest_market_data.py"
    assert manifest["window_start"] == "2026-01-05"
    assert manifest["window_end"] == "2026-01-07"


def test_republishing_the_same_window_is_a_skip_not_a_refusal(tmp_path: Path) -> None:
    _canonical_bars(tmp_path, SESSIONS)
    _dividend_store(tmp_path / "dividend-store", dt.date(2026, 1, 2))
    first = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[-1])
    second = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[-1])
    # every writer is immutable, so a partially completed run must resume rather
    # than abort -- the same tolerance `publish_market_datasets.py` documents
    assert first["bindings"] == second["bindings"]


def test_a_different_window_is_a_different_generation(tmp_path: Path) -> None:
    _canonical_bars(tmp_path, SESSIONS)
    _dividend_store(tmp_path / "dividend-store", dt.date(2026, 1, 2))
    full = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[-1])
    short = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[1])
    assert full["bindings"]["calendar_binding"]["generation_id"] != short["bindings"]["calendar_binding"]["generation_id"]
    assert short["row_counts"]["calendar"] == 2


def test_a_window_with_no_canonical_partitions_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "canonical" / "bars_daily" / "v2").mkdir(parents=True)
    with pytest.raises(subprocess.CalledProcessError) as exc:
        _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[-1])
    assert "no canonical bars partitions" in exc.value.stderr


def test_the_store_refuses_an_empty_frame(tmp_path: Path) -> None:
    store = BacktestMarketDatasetStore(tmp_path)
    with pytest.raises(ContractError, match="non-empty frame"):
        store.publish(
            pd.DataFrame(columns=["date", "instrument"]),
            dataset_type="calendar", window_start=SESSIONS[0], window_end=SESSIONS[-1],
            sources={"primary": "x"}, producer="test",
        )


def test_nullable_market_dataset_uses_versioned_null_identity_and_reads_back(tmp_path: Path) -> None:
    store = BacktestMarketDatasetStore(tmp_path)
    frame = pd.DataFrame({
        "date": ["2026-01-05"],
        "instrument": ["600000.XSHG"],
        "source_reason": [float("nan")],
    })
    manifest = store.publish(
        frame,
        dataset_type="suspension",
        window_start=SESSIONS[0],
        window_end=SESSIONS[0],
        sources={"fixture": "nullable-source-row"},
        producer="test",
    )

    assert manifest["dataset_version"] == "2.0.0"
    assert manifest["identity_profile"] == "rows-null-normalized-dtypes-v2"
    loaded = store.read_frame(
        manifest["generation_id"], manifest["data_checksum_sha256"],
        dataset_type="suspension",
    )
    assert pd.isna(loaded.loc[0, "source_reason"])

    object_null_frame = frame.assign(source_reason=pd.Series([None], dtype=object))
    object_null_manifest = store.publish(
        object_null_frame,
        dataset_type="suspension",
        window_start=SESSIONS[0],
        window_end=SESSIONS[0],
        sources={"fixture": "nullable-source-row"},
        producer="test",
    )
    assert object_null_manifest["generation_id"] != manifest["generation_id"]
    store.read_frame(
        object_null_manifest["generation_id"], object_null_manifest["data_checksum_sha256"],
        dataset_type="suspension",
    )


def test_backtest_market_dataset_v1_manifest_remains_readable(tmp_path: Path) -> None:
    frame = pd.DataFrame({
        "date": ["2026-01-05"],
        "instrument": ["600000.XSHG"],
    })
    generation = sha256_json({
        "dataset_type": "calendar",
        "window_start": SESSIONS[0].isoformat(),
        "window_end": SESSIONS[0].isoformat(),
        "columns": list(frame.columns),
        "rows": frame.to_dict(orient="records"),
    })
    directory = tmp_path / "backtest_market_data" / f"dataset={generation}"
    directory.mkdir(parents=True)
    data_path = directory / "data.parquet"
    frame.to_parquet(data_path, index=False)
    manifest = {
        "dataset_version": "1.0.0",
        "dataset_type": "calendar",
        "generation_id": generation,
        "window_start": SESSIONS[0].isoformat(),
        "window_end": SESSIONS[0].isoformat(),
        "columns": list(frame.columns),
        "row_count": len(frame),
        "data_checksum_sha256": file_sha256_bytes(data_path.read_bytes()),
        "sources": {"fixture": "historical-v1"},
        "producer": "test-v1-compatibility",
        "serialization_profile": "parquet-v1",
    }
    manifest["manifest_digest_sha256"] = sha256_json(manifest)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    loaded = BacktestMarketDatasetStore(tmp_path).read_frame(
        generation, manifest["data_checksum_sha256"], dataset_type="calendar"
    )
    pd.testing.assert_frame_equal(loaded, frame)


def test_the_store_refuses_a_frame_without_the_key_columns(tmp_path: Path) -> None:
    store = BacktestMarketDatasetStore(tmp_path)
    with pytest.raises(ContractError, match="requires a date column"):
        store.publish(
            pd.DataFrame([{"instrument": "600000.XSHG"}]),
            dataset_type="calendar", window_start=SESSIONS[0], window_end=SESSIONS[-1],
            sources={"primary": "x"}, producer="test",
        )


def test_a_published_frame_whose_bytes_drift_is_refused_on_read(tmp_path: Path) -> None:
    _canonical_bars(tmp_path, SESSIONS)
    _dividend_store(tmp_path / "dividend-store", dt.date(2026, 1, 2))
    report = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[-1])
    store = BacktestMarketDatasetStore(tmp_path)
    binding = report["bindings"]["calendar_binding"]
    data_path = tmp_path / "backtest_market_data" / f"dataset={binding['generation_id']}" / "data.parquet"
    pd.DataFrame([{"date": "1999-01-01", "instrument": "TAMPERED"}]).to_parquet(data_path, index=False)
    with pytest.raises(ContractError, match="tampered"):
        store.read_frame(
            binding["generation_id"], binding["checksum_sha256"],
            dataset_type="calendar", required_columns={"date"},
        )


def test_canonical_bar_tamper_blocks_market_publication_before_any_family(tmp_path: Path) -> None:
    _canonical_bars(tmp_path, SESSIONS)
    _dividend_store(tmp_path / "dividend-store", dt.date(2026, 1, 2))
    path = (tmp_path / "canonical" / "bars_daily" / "v2"
            / f"date={SESSIONS[0].isoformat()}" / "data.parquet")
    frame = pd.read_parquet(path)
    frame.loc[frame.instrument.eq("600000.XSHG"), "close"] = 10.1
    frame.to_parquet(path, index=False)

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--data-root", str(tmp_path),
         "--dividend-root", str(tmp_path / "dividend-store"),
         "--start", SESSIONS[0].isoformat(), "--end", SESSIONS[-1].isoformat()],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "data checksum mismatch" in result.stderr
    assert not (tmp_path / "backtest_market_data").exists()


def test_market_publisher_requires_v2_canonical_quality_readback(tmp_path: Path) -> None:
    from uq.contracts.artifacts import QualityReportStore
    from uq.contracts.canonical_v2 import CanonicalV2Store
    from uq.contracts.schema import load_schema

    session = SESSIONS[0]
    frame = pd.DataFrame([{
        "instrument": "600000.XSHG", "session_date": pd.Timestamp(session),
        "open": 10.0, "high": 10.5, "low": 9.5, "close": 10.0,
        "volume": 1000.0, "amount": 10000.0, "status": "trading",
        "limit_up": 11.0, "limit_down": 9.0, "adj_factor": 1.0,
    }])
    schema = load_schema(ROOT / "config/schemas/bars_daily.v2.yaml")
    store = CanonicalV2Store(tmp_path)
    generation = store.prepare_generation(schema, session, frame, {}, {})
    report_path = QualityReportStore().save(tmp_path, {
        "report_version": 1, "binding_type": "canonical_v2",
        "bound_generation_id": generation, "policy": "reject_all", "status": "passed",
        "checks": [{"name": "coverage", "threshold": 0, "observed": 0,
                    "level": "error", "result": "passed"}],
        "errors": [], "warnings": [],
    }) / "report.json"
    store.publish(schema, session, frame, {}, {},
                  quality_checksum=file_sha256_bytes(report_path.read_bytes()))
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert len(module._canonical_frame(tmp_path, session)) == 1

    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["status"] = "failed"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ContractError):
        module._canonical_frame(tmp_path, session)


def test_market_publisher_rejects_a_self_consistent_wrong_schema_pin(tmp_path: Path) -> None:
    from uq.contracts.manifest import anchor_generation_id

    _canonical_bars(tmp_path, [SESSIONS[0]])
    path = (tmp_path / "canonical" / "bars_daily" / "v2"
            / f"date={SESSIONS[0].isoformat()}" / "manifest.json")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["schema_checksum_sha256"] = "0" * 64
    manifest.pop("generation_id")
    manifest.pop("trust_anchor_sha256")
    manifest["generation_id"] = sha256_json(manifest)
    manifest["trust_anchor_sha256"] = anchor_generation_id(manifest["generation_id"])
    path.write_text(json.dumps(manifest), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(ContractError, match="schema checksum mismatch"):
        module._canonical_frame(tmp_path, SESSIONS[0])


def test_the_ex_date_not_the_announcement_date_decides_window_membership(tmp_path: Path) -> None:
    """The window filter is on `ex_date`, and an announcement may precede it.

    The disclosure store is announcement-anchored, so a partition dated before the
    window is ordinary; an ex-date inside the window must still be included, and an
    announcement inside the window whose ex-date lands after it must still be
    excluded.  Getting this backwards either widens the exclusion set past the
    window or silently drops this window's event.
    """
    _canonical_bars(tmp_path, SESSIONS)
    # Announced before the window, ex-date inside it.
    _dividend_store(tmp_path / "dividend-store", dt.date(2026, 1, 2))
    report = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[-1])
    store = BacktestMarketDatasetStore(tmp_path)
    binding = report["bindings"]["corporate_action_binding"]
    corporate = store.read_frame(
        binding["dataset_generation_id"], binding["data_checksum_sha256"],
        dataset_type="corporate_action", required_columns={"date", "instrument"},
    )
    assert set(corporate["date"]) == {"2026-01-06"}

    # Extend the window past the second ex-date: it now joins.
    wider = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=dt.date(2026, 1, 12))
    wider_corporate = store.read_frame(
        wider["bindings"]["corporate_action_binding"]["dataset_generation_id"],
        wider["bindings"]["corporate_action_binding"]["data_checksum_sha256"],
        dataset_type="corporate_action", required_columns={"date", "instrument"},
    )
    assert set(wider_corporate["date"]) == {"2026-01-06", "2026-01-09"}
    # still no 预案 row, and still no ex-date from any other announcement
    assert set(wider_corporate["instrument"]) == {"600000.XSHG", "600519.XSHG"}


def test_an_all_trading_window_publishes_an_explicit_negative_row(tmp_path: Path) -> None:
    """A window with no suspensions is a state, not a missing input.

    The store refuses an empty frame, so an all-trading window must publish an
    explicit "nothing suspended" marker rather than failing: a genuinely
    event-free window has to remain publishable and readable.
    """
    for session in SESSIONS:
        frame = pd.DataFrame(
            [{"instrument": "600000.XSHG", "session_date": session, "open": 10.0,
              "high": 10.5, "low": 9.5, "close": 10.0, "volume": 1000.0,
              "amount": 10000.0, "status": "trading"}]
        )
        _publish_canonical_bars(tmp_path, session, frame)
    _dividend_store(tmp_path / "dividend-store", dt.date(2026, 1, 2))
    report = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[-1])
    store = BacktestMarketDatasetStore(tmp_path)
    suspension = store.read_frame(
        report["bindings"]["suspension_binding"]["dataset_generation_id"],
        report["bindings"]["suspension_binding"]["data_checksum_sha256"],
        dataset_type="suspension", required_columns={"date", "instrument", "suspended"},
    )
    assert len(suspension) == 1
    assert not suspension["suspended"].astype(bool).any()
    # and the backtest's own derivation of suspended names yields the empty set
    suspended = suspension.loc[suspension["suspended"].astype(bool)]
    assert set(suspended["instrument"]) == set()


def test_an_instrument_absent_from_a_session_is_recorded_as_suspended(tmp_path: Path) -> None:
    """A name with no row on a session has no `status` to read.

    The bars partitions are per-session and only carry rows the vendor returned,
    so a genuinely suspended name simply has no row.  A `status`-only read is
    blind to it, the suspension family then omits it, and the backtest marks to
    market a holding it has no price for -- refusing the whole run at the last
    stage.  Recording absence explicitly is the conservative direction.
    """
    def _publish(session: dt.date, instruments: list[str]) -> None:
        frame = pd.DataFrame(
            [{"instrument": name, "session_date": session, "open": 10.0,
              "high": 10.5, "low": 9.5, "close": 10.0, "volume": 1000.0,
              "amount": 10000.0, "status": "trading"}
             for name in instruments]
        )
        _publish_canonical_bars(tmp_path, session, frame)

    # 000001.XSHE trades on the first session and is absent from the second.
    _publish(SESSIONS[0], ["600000.XSHG", "000001.XSHE"])
    _publish(SESSIONS[1], ["600000.XSHG"])
    _dividend_store(tmp_path / "dividend-store", dt.date(2026, 1, 2))
    report = _run(tmp_path, tmp_path / "dividend-store", start=SESSIONS[0], end=SESSIONS[1])
    store = BacktestMarketDatasetStore(tmp_path)
    suspension = store.read_frame(
        report["bindings"]["suspension_binding"]["dataset_generation_id"],
        report["bindings"]["suspension_binding"]["data_checksum_sha256"],
        dataset_type="suspension", required_columns={"date", "instrument", "suspended"},
    )
    absent = suspension[
        (suspension["instrument"] == "000001.XSHE")
        & (suspension["suspended"].astype(bool))
    ]
    assert set(absent["date"]) == {SESSIONS[1].isoformat()}
    # the session it does trade on is not marked
    assert SESSIONS[0].isoformat() not in set(absent["date"])


def test_v4_publishes_complete_implemented_dividend_and_rights_coverage_panel(tmp_path: Path) -> None:
    from uq.backtest.corporate_actions import normalize_action_events
    from uq.contracts.dividend_events import DividendEventStore

    announcement = dt.date(2026, 1, 2)
    event_root = tmp_path / "dividend-store"
    DividendEventStore(event_root).publish(
        ann_date=announcement, source="test:dividend",
        source_fetched_at=dt.datetime(2026, 1, 2, 9, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        frame=pd.DataFrame([{
            "ts_code": "600000.SH", "end_date": "2025-12-31", "div_proc": "实施",
            "ex_date": "2026-01-06", "record_date": "2026-01-05",
            "pay_date": "2026-01-07", "div_listdate": "2026-01-07",
            "cash_div": 0.02, "cash_div_tax": 0.02, "stk_div": 0.0,
            "stk_bo_rate": 0.0, "stk_co_rate": 0.0,
            "ann_date": announcement.isoformat(), "imp_ann_date": announcement.isoformat(),
        }]),
    )
    review = tmp_path / "corporate-action-review.json"
    review.write_text(json.dumps({
        "window_start": SESSIONS[0].isoformat(), "window_end": SESSIONS[2].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review-2026-01",
        "dividend_coverage_complete": True,
        "dividend_source_approval_ref": "dividend-coverage-review-2026-01",
        "exclusions": [],
    }), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    panel = module._corporate_action_events_frame(
        event_root, SESSIONS[0], SESSIONS[2], SESSIONS, review,
    )
    manifest = BacktestMarketDatasetStore(tmp_path).publish(
        panel, dataset_type="corporate_action_events", window_start=SESSIONS[0],
        window_end=SESSIONS[2], sources={"primary": "DividendEventStore"}, producer="test",
    )
    readback = BacktestMarketDatasetStore(tmp_path).read_frame(
        manifest["generation_id"], manifest["data_checksum_sha256"],
        dataset_type="corporate_action_events",
    )
    schedule = normalize_action_events(
        readback, start_date=SESSIONS[0].isoformat(), end_date=SESSIONS[2].isoformat(),
        trading_dates=[item.isoformat() for item in SESSIONS],
    )
    assert len(schedule["dividend_events"]) == 1
    assert schedule["rights_issue_instruments"] == set()
    assert set(readback["event_type"]) == {"dividend", "dividend_coverage", "rights_issue_coverage"}

    incomplete = json.loads(review.read_text(encoding="utf-8"))
    incomplete["dividend_coverage_complete"] = False
    review.write_text(json.dumps(incomplete), encoding="utf-8")
    with pytest.raises(ContractError, match="complete dividend and rights coverage"):
        module._corporate_action_events_frame(event_root, SESSIONS[0], SESSIONS[2], SESSIONS, review)


def test_v4_special_review_excludes_unmodeled_distribution_and_binds_source_bytes(tmp_path: Path) -> None:
    from uq.contracts.dividend_events import DividendEventStore

    _canonical_bars(tmp_path, SESSIONS)
    for session in SESSIONS:
        path = tmp_path / "canonical/bars_daily/v2" / f"date={session}" / "data.parquet"
        frame = pd.read_parquet(path)
        frame["adj_factor"] = 1.0
        frame.to_parquet(path, index=False)
        _reseal_canonical_bars(tmp_path, session)
    dividend_root = tmp_path / "dividends"
    DividendEventStore(dividend_root).publish(
        ann_date=dt.date(2026, 1, 2), source="test:dividend",
        source_fetched_at=dt.datetime(2026, 1, 2, 9, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        frame=pd.DataFrame([{
            "ts_code": "600000.SH", "end_date": "2025-12-31", "div_proc": "实施",
            "ann_date": "2026-01-02", "imp_ann_date": "2026-01-02",
            "record_date": SESSIONS[0].isoformat(), "ex_date": SESSIONS[1].isoformat(),
            "pay_date": None, "div_listdate": SESSIONS[2].isoformat(),
            "cash_div": None, "cash_div_tax": None, "stk_div": 1.34278,
            "stk_bo_rate": None, "stk_co_rate": 1.34278,
        }]),
    )
    source_path = tmp_path / "sources" / "restructuring.pdf"
    source_path.parent.mkdir()
    source_path.write_bytes(b"synthetic issuer restructuring notice")
    digest = file_sha256_bytes(source_path.read_bytes())
    later_source_path = tmp_path / "sources" / "later-restructuring.pdf"
    later_source_path.write_bytes(b"second synthetic issuer restructuring notice")
    later_digest = file_sha256_bytes(later_source_path.read_bytes())
    review = tmp_path / "corporate-action-review-v2.json"
    review.write_text(json.dumps({
        "review_version": 2,
        "window_start": SESSIONS[0].isoformat(), "window_end": SESSIONS[-1].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review",
        "dividend_coverage_complete": True, "dividend_source_approval_ref": "dividend-review",
        "special_action_coverage_complete": True,
        "special_source_approval_ref": "special-review",
        "exclusions": [],
        "special_exclusions": [{
            "instrument": "600000.XSHG", "ex_date": SESSIONS[1].isoformat(),
            "source_announcement_date": "2026-01-02", "reason": "bankruptcy_restructuring",
            "source_document_path": "sources/restructuring.pdf",
            "source_document_sha256": digest,
        }, {
            "instrument": "600000.XSHG", "ex_date": SESSIONS[2].isoformat(),
            "source_announcement_date": "2026-01-02", "reason": "followup_restructuring",
            "source_document_path": "sources/later-restructuring.pdf",
            "source_document_sha256": later_digest,
        }],
    }), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--data-root", str(tmp_path),
         "--dividend-root", str(dividend_root), "--contract-version", "4",
         "--corporate-action-review-json", str(review),
         "--start", SESSIONS[0].isoformat(), "--end", SESSIONS[-1].isoformat()],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    binding = json.loads(result.stdout)["bindings"]["corporate_action_binding"]
    store = BacktestMarketDatasetStore(tmp_path)
    manifest = store.read_manifest_by(binding["dataset_generation_id"],
                                      dataset_type="corporate_action_events")
    assert manifest["dataset_version"] == "3.0.0"
    panel = store.read_frame(binding["dataset_generation_id"],
                             binding["data_checksum_sha256"],
                             dataset_type="corporate_action_events")
    assert set(panel.event_type) == {
        "dividend_coverage", "rights_issue_coverage",
        "special_action_coverage", "special_action_exclusion",
    }
    assert set(panel.loc[panel.event_type.eq("special_action_exclusion"),
                         "source_record_id"]) == {digest, later_digest}
    source_path.write_bytes(b"changed issuer notice")
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(ContractError, match="source document checksum mismatch"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review,
        )
    source_path.write_bytes(b"synthetic issuer restructuring notice")
    late = json.loads(review.read_text(encoding="utf-8"))
    late["special_exclusions"][0]["source_announcement_date"] = "2026-01-20"
    review.write_text(json.dumps(late), encoding="utf-8")
    with pytest.raises(ContractError, match="special-action exclusion date"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review,
        )


@pytest.mark.parametrize(
    ("amounts", "kind", "expected"),
    [((0.3467605, 0.6439837), "sum_distinct", 0.9907442),
     ((0.15, 0.15), "deduplicate", 0.15)],
)
def test_v4_same_day_dividend_requires_reviewed_single_entitlement(
    tmp_path: Path, amounts: tuple[float, float], kind: str, expected: float,
) -> None:
    from uq.backtest.corporate_actions import normalize_action_events
    from uq.contracts.dividend_events import DividendEventStore

    _canonical_bars(tmp_path, SESSIONS)
    for session in SESSIONS:
        path = tmp_path / "canonical/bars_daily/v2" / f"date={session}" / "data.parquet"
        frame = pd.read_parquet(path)
        frame["adj_factor"] = 1.0
        frame.to_parquet(path, index=False)
        _reseal_canonical_bars(tmp_path, session)
    dividend_root = tmp_path / "dividends"
    store = DividendEventStore(dividend_root)
    store.publish(
        ann_date=dt.date(2026, 1, 2), source="test:dividend",
        source_fetched_at=dt.datetime(2026, 1, 2, 9, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        frame=pd.DataFrame([{
            "ts_code": "600000.SH", "end_date": end_date, "div_proc": "实施",
            "ann_date": "2026-01-02", "imp_ann_date": "2026-01-02",
            "record_date": SESSIONS[0].isoformat(), "ex_date": SESSIONS[1].isoformat(),
            "pay_date": SESSIONS[1].isoformat(), "div_listdate": None,
            "cash_div": cash, "cash_div_tax": cash, "stk_div": 0.0,
            "stk_bo_rate": None, "stk_co_rate": None,
        } for end_date, cash in zip(("2025-09-30", "2025-12-31"), amounts)]),
    )
    source_ids = sorted(store.read_events(dt.date(2026, 1, 2))["record_id"].tolist())
    evidence_path = tmp_path / "sources" / "issuer-notice.pdf"
    evidence_path.parent.mkdir()
    evidence_path.write_bytes(b"synthetic reviewed combined dividend notice")
    review = {
        "review_version": 3,
        "window_start": SESSIONS[0].isoformat(), "window_end": SESSIONS[-1].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review",
        "dividend_coverage_complete": True, "dividend_source_approval_ref": "dividend-review",
        "special_action_coverage_complete": True, "special_source_approval_ref": "special-review",
        "exclusions": [], "special_exclusions": [],
        "same_day_resolutions": [{
            "instrument": "600000.XSHG", "ex_date": SESSIONS[1].isoformat(),
            "resolution_kind": kind, "source_record_ids": source_ids,
            "selected_record_id": (source_ids[0] if kind == "deduplicate" else None),
            "expected_cash_div_after_tax_per_share": expected,
            "expected_stock_div_per_share": 0.0,
            "source_document_path": "sources/issuer-notice.pdf",
            "source_document_sha256": file_sha256_bytes(evidence_path.read_bytes()),
        }],
    }
    review_path = tmp_path / "corporate-action-review-v3.json"
    review_path.write_text(json.dumps(review), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    legacy = dict(review)
    legacy["review_version"] = 2
    legacy.pop("same_day_resolutions")
    review_path.write_text(json.dumps(legacy), encoding="utf-8")
    with pytest.raises(ContractError, match="ambiguous latest implemented dividend"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
        )
    wrong_ids = json.loads(json.dumps(review))
    wrong_ids["same_day_resolutions"][0]["source_record_ids"][0] = "0" * 64
    wrong_ids["same_day_resolutions"][0]["source_record_ids"].sort()
    if kind == "deduplicate":
        wrong_ids["same_day_resolutions"][0]["selected_record_id"] = "0" * 64
    review_path.write_text(json.dumps(wrong_ids), encoding="utf-8")
    with pytest.raises(ContractError, match="source ids differ"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
        )
    wrong_total = json.loads(json.dumps(review))
    wrong_total["same_day_resolutions"][0]["expected_cash_div_after_tax_per_share"] += 0.01
    review_path.write_text(json.dumps(wrong_total), encoding="utf-8")
    with pytest.raises(ContractError, match="total differs"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
        )
    if kind == "sum_distinct":
        wrong_kind = json.loads(json.dumps(review))
        decision = wrong_kind["same_day_resolutions"][0]
        decision["resolution_kind"] = "deduplicate"
        decision["selected_record_id"] = source_ids[0]
        decision["expected_cash_div_after_tax_per_share"] = amounts[0]
        review_path.write_text(json.dumps(wrong_kind), encoding="utf-8")
        with pytest.raises(ContractError, match="discard distinct amounts"):
            module._corporate_action_events_frame(
                dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
            )
    review_path.write_text(json.dumps(review), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--data-root", str(tmp_path),
         "--dividend-root", str(dividend_root), "--contract-version", "4",
         "--corporate-action-review-json", str(review_path),
         "--start", SESSIONS[0].isoformat(), "--end", SESSIONS[-1].isoformat()],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    binding = json.loads(result.stdout)["bindings"]["corporate_action_binding"]
    market = BacktestMarketDatasetStore(tmp_path)
    manifest = market.read_manifest_by(binding["dataset_generation_id"],
                                       dataset_type="corporate_action_events")
    assert manifest["dataset_version"] == "4.0.0"
    panel = market.read_frame(binding["dataset_generation_id"],
                              binding["data_checksum_sha256"],
                              dataset_type="corporate_action_events")
    schedule = normalize_action_events(
        panel, start_date=SESSIONS[0].isoformat(), end_date=SESSIONS[-1].isoformat(),
        trading_dates=[session.isoformat() for session in SESSIONS],
    )
    assert len(schedule["dividend_events"]) == 1
    assert schedule["dividend_events"][0]["cash_div_after_tax"] == expected
    assert schedule["dividend_resolution_coverage"] is not None
    evidence_path.write_bytes(b"changed reviewed notice")
    with pytest.raises(ContractError, match="same-day dividend source document checksum mismatch"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
        )


@pytest.mark.parametrize(
    ("earlier_end_date", "blocked"),
    [("2025-03-31", True), ("2025-12-31", False)],
)
def test_cross_announcement_distinct_plans_cannot_silently_drop_cash(
    tmp_path: Path, earlier_end_date: str, blocked: bool,
) -> None:
    """A separate plan needs review; an updated record of one plan stays latest."""
    from uq.contracts.dividend_events import DividendEventStore

    dividend_root = tmp_path / "dividends"
    store = DividendEventStore(dividend_root)
    for announcement, end_date, cash, stock in (
        ("2026-01-02", earlier_end_date, 1.23, 0.0),
        ("2026-01-05", "2025-12-31", 3.07, 0.5),
    ):
        store.publish(
            ann_date=dt.date.fromisoformat(announcement), source="test:dividend",
            source_fetched_at=dt.datetime(2026, 1, 5, tzinfo=dt.timezone.utc),
            frame=pd.DataFrame([{
                "ts_code": "600188.SH", "end_date": end_date, "div_proc": "实施",
                "ann_date": announcement, "imp_ann_date": "2026-01-05",
                "record_date": SESSIONS[0].isoformat(),
                "ex_date": SESSIONS[1].isoformat(),
                "pay_date": SESSIONS[1].isoformat(),
                "div_listdate": SESSIONS[1].isoformat() if stock else None,
                "cash_div": cash, "cash_div_tax": cash, "stk_div": stock,
                "stk_bo_rate": stock, "stk_co_rate": 0.0,
            }]),
        )
    review_path = tmp_path / "review.json"
    review_path.write_text(json.dumps({
        "review_version": 4,
        "window_start": SESSIONS[0].isoformat(),
        "window_end": SESSIONS[-1].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review",
        "dividend_coverage_complete": True,
        "dividend_source_approval_ref": "dividend-review",
        "special_action_coverage_complete": True,
        "special_source_approval_ref": "special-review",
        "exclusions": [], "special_exclusions": [], "same_day_resolutions": [],
        "pure_share_zero_cash_resolutions": [],
    }), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if blocked:
        with pytest.raises(ContractError, match="distinct implemented dividend plans"):
            module._corporate_action_events_frame(
                dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
                allow_bonus_tax_account=True,
            )
    else:
        panel = module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
            allow_bonus_tax_account=True,
        )
        dividend = panel.loc[panel["event_type"].eq("dividend")].iloc[0]
        assert dividend["cash_div_after_tax"] == 3.07


def test_v7_cross_announcement_issuer_review_binds_all_source_ids_and_totals(
    tmp_path: Path,
) -> None:
    from uq.contracts.dividend_events import DividendEventStore

    _canonical_bars(tmp_path, SESSIONS)
    for session in SESSIONS:
        path = tmp_path / "canonical/bars_daily/v2" / f"date={session}" / "data.parquet"
        bars = pd.read_parquet(path)
        bars["adj_factor"] = 1.0
        bars.to_parquet(path, index=False)
        _reseal_canonical_bars(tmp_path, session)
    dividend_root = tmp_path / "dividends"
    store = DividendEventStore(dividend_root)
    cases = (
        ("600188", 1.23, 3.07, 0.5, "sum_source_components", 4.30),
        ("600600", 0.5, 1.8, 0.0, "issuer_total", 1.8),
        ("601828", 0.046, 0.046, 0.0, "issuer_total", 0.08),
        ("301381", 0.25, 0.25, 0.0, "issuer_total", 0.25),
    )
    for announcement, earlier in (("2026-01-02", True), ("2026-01-05", False)):
        store.publish(
            ann_date=dt.date.fromisoformat(announcement), source="test:dividend",
            source_fetched_at=dt.datetime(2026, 1, 5, tzinfo=dt.timezone.utc),
            frame=pd.DataFrame([{
                "ts_code": f"{code}.SH" if code.startswith("6") else f"{code}.SZ",
                "end_date": "2025-03-31" if earlier else "2025-12-31",
                "div_proc": "实施", "ann_date": announcement,
                "imp_ann_date": "2026-01-05", "record_date": SESSIONS[0].isoformat(),
                "ex_date": SESSIONS[1].isoformat(), "pay_date": SESSIONS[1].isoformat(),
                "div_listdate": SESSIONS[1].isoformat() if not earlier and stock else None,
                "cash_div": old_cash if earlier else new_cash,
                "cash_div_tax": old_cash if earlier else new_cash,
                "stk_div": 0.0 if earlier else stock,
                "stk_bo_rate": 0.0 if earlier else stock, "stk_co_rate": 0.0,
            } for code, old_cash, new_cash, stock, _, _ in cases]),
        )
    first = store.read_events(dt.date(2026, 1, 2))
    latest = store.read_events(dt.date(2026, 1, 5))
    decisions = []
    for code, _, _, stock, kind, expected_cash in cases:
        instrument = f"{code}.XSHG" if code.startswith("6") else f"{code}.XSHE"
        source_ids = sorted(first.loc[first.instrument.eq(instrument), "record_id"].tolist()
                            + latest.loc[latest.instrument.eq(instrument), "record_id"].tolist())
        included = (source_ids if kind == "sum_source_components"
                    else latest.loc[latest.instrument.eq(instrument), "record_id"].tolist())
        issuer = tmp_path / f"sources/{code}.pdf"
        issuer.parent.mkdir(exist_ok=True)
        issuer.write_bytes(f"synthetic issuer total {code}: {expected_cash}".encode())
        decisions.append({
            "instrument": instrument, "ex_date": SESSIONS[1].isoformat(),
            "resolution_kind": kind, "source_record_ids": source_ids,
            "included_record_ids": sorted(included),
            "expected_cash_div_after_tax_per_share": expected_cash,
            "expected_stock_div_per_share": stock,
            "issuer_notice_date": "2026-01-05",
            "source_document_path": f"sources/{code}.pdf",
            "source_document_sha256": file_sha256_bytes(issuer.read_bytes()),
        })
    review = {
        "review_version": 5,
        "account_class": "domestic_individual_ordinary_a_share",
        "window_start": SESSIONS[0].isoformat(),
        "window_end": SESSIONS[-1].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review",
        "dividend_coverage_complete": True,
        "dividend_source_approval_ref": "dividend-review",
        "special_action_coverage_complete": True,
        "special_source_approval_ref": "special-review",
        "exclusions": [], "special_exclusions": [], "same_day_resolutions": [],
        "pure_share_zero_cash_resolutions": [],
        "cross_announcement_resolutions": decisions,
    }
    review_path = tmp_path / "review-v5.json"
    review_path.write_text(json.dumps(review), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    panel = module._corporate_action_events_frame(
        dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
        allow_bonus_tax_account=True,
    )
    dividends = panel.loc[panel.event_type.eq("dividend")].set_index("instrument")
    assert dividends["cash_div_after_tax"].to_dict() == {
        "600188.XSHG": 4.3, "600600.XSHG": 1.8,
        "601828.XSHG": 0.08, "301381.XSHE": 0.25,
    }
    assert dividends.loc["600188.XSHG", "stock_div_per_share"] == 0.5
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--data-root", str(tmp_path),
         "--dividend-root", str(dividend_root), "--contract-version", "5",
         "--corporate-action-review-json", str(review_path),
         "--start", SESSIONS[0].isoformat(), "--end", SESSIONS[-1].isoformat()],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    binding = json.loads(result.stdout)["bindings"]["corporate_action_binding"]
    market = BacktestMarketDatasetStore(tmp_path)
    manifest = market.read_manifest_by(binding["dataset_generation_id"],
                                       dataset_type="corporate_action_events")
    assert manifest["dataset_version"] == "7.0.0"
    readback = market.read_frame(binding["dataset_generation_id"],
                                 binding["data_checksum_sha256"],
                                 dataset_type="corporate_action_events")
    assert len(readback.loc[readback.event_type.eq("dividend")]) == 4

    wrong_sum = json.loads(json.dumps(review))
    wrong_sum["cross_announcement_resolutions"][0]["expected_cash_div_after_tax_per_share"] = 4.31
    review_path.write_text(json.dumps(wrong_sum), encoding="utf-8")
    with pytest.raises(ContractError, match="source sum differs"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
            allow_bonus_tax_account=True,
        )
    wrong = json.loads(json.dumps(review))
    wrong["cross_announcement_resolutions"][2]["source_record_ids"] = sorted([
        "0" * 64, *wrong["cross_announcement_resolutions"][2]["included_record_ids"],
    ])
    review_path.write_text(json.dumps(wrong), encoding="utf-8")
    with pytest.raises(ContractError, match="source ids differ"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
            allow_bonus_tax_account=True,
        )
    wrong_class = json.loads(json.dumps(review))
    wrong_class["account_class"] = "institutional_a_share"
    review_path.write_text(json.dumps(wrong_class), encoding="utf-8")
    with pytest.raises(ContractError):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
            allow_bonus_tax_account=True,
        )
    review_path.write_text(json.dumps(review), encoding="utf-8")
    (tmp_path / "sources/601828.pdf").write_bytes(b"changed issuer notice")
    with pytest.raises(ContractError, match="cross-announcement dividend source document checksum mismatch"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
            allow_bonus_tax_account=True,
        )


def test_v5_domestic_account_panel_excludes_b_share_distributions(tmp_path: Path) -> None:
    from uq.contracts.dividend_events import DividendEventStore

    dividend_root = tmp_path / "dividends"
    DividendEventStore(dividend_root).publish(
        ann_date=dt.date(2026, 1, 2), source="test:dividend",
        source_fetched_at=dt.datetime(2026, 1, 2, 9, tzinfo=dt.timezone.utc),
        frame=pd.DataFrame([
            {
                "ts_code": "600000.SH", "end_date": "2025-12-31", "div_proc": "实施",
                "ann_date": "2026-01-02", "imp_ann_date": "2026-01-02",
                "record_date": SESSIONS[0].isoformat(),
                "ex_date": SESSIONS[1].isoformat(),
                "pay_date": SESSIONS[2].isoformat(), "div_listdate": None,
                "cash_div": 0.1, "cash_div_tax": 0.1, "stk_div": 0.0,
                "stk_bo_rate": 0.0, "stk_co_rate": 0.0,
            },
            {
                "ts_code": "900901.SH", "end_date": "2025-12-31", "div_proc": "实施",
                "ann_date": "2026-01-02", "imp_ann_date": "2026-01-02",
                "record_date": SESSIONS[1].isoformat(),
                "ex_date": SESSIONS[0].isoformat(),
                "pay_date": SESSIONS[2].isoformat(), "div_listdate": None,
                "cash_div": 0.01, "cash_div_tax": 0.01, "stk_div": 0.0,
                "stk_bo_rate": 0.0, "stk_co_rate": 0.0,
            },
        ]),
    )
    review = tmp_path / "review-v5.json"
    review.write_text(json.dumps({
        "review_version": 5,
        "account_class": "domestic_individual_ordinary_a_share",
        "window_start": SESSIONS[0].isoformat(),
        "window_end": SESSIONS[-1].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review",
        "dividend_coverage_complete": True,
        "dividend_source_approval_ref": "dividend-review",
        "special_action_coverage_complete": True,
        "special_source_approval_ref": "special-review",
        "exclusions": [], "special_exclusions": [], "same_day_resolutions": [],
        "pure_share_zero_cash_resolutions": [],
        "cross_announcement_resolutions": [],
    }), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    panel = module._corporate_action_events_frame(
        dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review,
        allow_bonus_tax_account=True,
    )
    dividends = panel.loc[panel["event_type"].eq("dividend")]
    assert dividends["instrument"].tolist() == ["600000.XSHG"]


def test_v5_pure_share_null_cash_requires_exact_issuer_review(tmp_path: Path) -> None:
    from uq.backtest.corporate_actions import normalize_action_events
    from uq.contracts.dividend_events import DividendEventStore

    _canonical_bars(tmp_path, SESSIONS)
    for session in SESSIONS:
        path = tmp_path / "canonical/bars_daily/v2" / f"date={session}" / "data.parquet"
        frame = pd.read_parquet(path)
        frame["adj_factor"] = 1.0
        frame.to_parquet(path, index=False)
        _reseal_canonical_bars(tmp_path, session)
    dividend_root = tmp_path / "dividends"
    source = DividendEventStore(dividend_root)
    source.publish(
        ann_date=dt.date(2026, 1, 2), source="test:dividend",
        source_fetched_at=dt.datetime(2026, 1, 2, 9, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        frame=pd.DataFrame([{
            "ts_code": "600000.SH", "end_date": "2025-12-31", "div_proc": "实施",
            "ann_date": "2026-01-02", "imp_ann_date": "2026-01-02",
            "record_date": SESSIONS[0].isoformat(), "ex_date": SESSIONS[1].isoformat(),
            "pay_date": None, "div_listdate": SESSIONS[2].isoformat(),
            "cash_div": None, "cash_div_tax": None, "stk_div": 0.4,
            "stk_bo_rate": None, "stk_co_rate": 0.4,
        }]),
    )
    source_id = source.read_events(dt.date(2026, 1, 2)).iloc[0]["record_id"]
    notice = tmp_path / "sources/issuer-notice.pdf"
    notice.parent.mkdir()
    notice.write_bytes(b"issuer implementation: registered holders receive 4 shares per 10; no cash")
    decision = {
        "instrument": "600000.XSHG", "ex_date": SESSIONS[1].isoformat(),
        "source_record_id": source_id,
        "expected_cash_div_after_tax_per_share": 0,
        "expected_stock_div_per_share": 0.4,
        "issuer_notice_date": "2026-01-02",
        "source_document_path": "sources/issuer-notice.pdf",
        "source_document_sha256": file_sha256_bytes(notice.read_bytes()),
    }
    review = {
        "review_version": 4,
        "window_start": SESSIONS[0].isoformat(), "window_end": SESSIONS[-1].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review",
        "dividend_coverage_complete": True, "dividend_source_approval_ref": "dividend-review",
        "special_action_coverage_complete": True, "special_source_approval_ref": "special-review",
        "exclusions": [], "special_exclusions": [], "same_day_resolutions": [],
        "pure_share_zero_cash_resolutions": [decision],
    }
    review_path = tmp_path / "corporate-action-review-v4.json"
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    legacy = json.loads(json.dumps(review))
    legacy["review_version"] = 3
    legacy.pop("pure_share_zero_cash_resolutions")
    review_path.write_text(json.dumps(legacy), encoding="utf-8")
    with pytest.raises(ContractError, match="reviewed zero-cash evidence"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
        )
    for field, wrong in [("source_record_id", "0" * 64),
                         ("expected_stock_div_per_share", 0.45),
                         ("issuer_notice_date", "2026-01-01")]:
        changed = json.loads(json.dumps(review))
        changed["pure_share_zero_cash_resolutions"][0][field] = wrong
        review_path.write_text(json.dumps(changed), encoding="utf-8")
        with pytest.raises(ContractError, match="reviewed zero-cash evidence"):
            module._corporate_action_events_frame(
                dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
            )
    changed = json.loads(json.dumps(review))
    changed["pure_share_zero_cash_resolutions"][0]["expected_cash_div_after_tax_per_share"] = 0.01
    review_path.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ContractError):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
        )
    review_path.write_text(json.dumps(review), encoding="utf-8")
    notice.write_bytes(b"changed notice")
    with pytest.raises(ContractError, match="pure-share zero-cash source document checksum mismatch"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
        )
    notice.write_bytes(b"issuer implementation: registered holders receive 4 shares per 10; no cash")
    changed = json.loads(json.dumps(review))
    unused = dict(decision, instrument="000001.XSHE")
    changed["pure_share_zero_cash_resolutions"].append(unused)
    review_path.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ContractError, match="unused decisions"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
        )
    review_path.write_text(json.dumps(review), encoding="utf-8")

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--data-root", str(tmp_path),
             "--dividend-root", str(dividend_root), "--contract-version", "4",
             "--corporate-action-review-json", str(review_path),
             "--start", SESSIONS[0].isoformat(), "--end", SESSIONS[-1].isoformat()],
            capture_output=True, text=True,
        )

    first = run()
    assert first.returncode == 0, first.stderr
    second = run()
    assert second.returncode == 0, second.stderr
    assert json.loads(first.stdout)["bindings"] == json.loads(second.stdout)["bindings"]
    binding = json.loads(first.stdout)["bindings"]["corporate_action_binding"]
    market = BacktestMarketDatasetStore(tmp_path)
    manifest = market.read_manifest_by(binding["dataset_generation_id"],
                                       dataset_type="corporate_action_events")
    assert manifest["dataset_version"] == "5.0.0"
    panel = market.read_frame(binding["dataset_generation_id"],
                              binding["data_checksum_sha256"],
                              dataset_type="corporate_action_events")
    assert panel.event_type.eq("pure_share_cash_coverage").sum() == 1
    event = panel.loc[panel.event_type.eq("dividend")].iloc[0]
    assert event["cash_div_after_tax"] == 0
    assert event["stock_div_per_share"] == 0.4
    assert event["reason"] == "reviewed_pure_share_zero_cash"
    assert event["event_id"] != source_id
    schedule = normalize_action_events(
        panel, start_date=SESSIONS[0].isoformat(), end_date=SESSIONS[-1].isoformat(),
        trading_dates=[session.isoformat() for session in SESSIONS],
    )
    assert schedule["pure_share_cash_coverage"] is not None
    assert len(schedule["dividend_events"]) == 1


@pytest.mark.parametrize("cash", [None, 0.0])
def test_v5_pure_share_review_cannot_waive_bonus_share_tax(
    tmp_path: Path, cash: float | None,
) -> None:
    """A cash amount or issuer review cannot declare a later bonus tax zero."""
    from uq.contracts.dividend_events import DividendEventStore

    dividend_root = tmp_path / "dividends"
    store = DividendEventStore(dividend_root)
    store.publish(
        ann_date=dt.date(2026, 1, 2), source="test:dividend",
        source_fetched_at=dt.datetime(2026, 1, 2, 9, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        frame=pd.DataFrame([{
            "ts_code": "688466.SH", "end_date": "2025-12-31", "div_proc": "实施",
            "ann_date": "2026-01-02", "imp_ann_date": "2026-01-02",
            "record_date": SESSIONS[0].isoformat(), "ex_date": SESSIONS[1].isoformat(),
            "pay_date": None, "div_listdate": SESSIONS[2].isoformat(),
            "cash_div": cash, "cash_div_tax": cash, "stk_div": 0.2,
            "stk_bo_rate": 0.2, "stk_co_rate": None,
        }]),
    )
    source_id = store.read_events(dt.date(2026, 1, 2)).iloc[0]["record_id"]
    notice = tmp_path / "sources/bonus-notice.pdf"
    notice.parent.mkdir()
    notice.write_bytes(b"issuer: bonus shares, zero cash, holder-dependent tax on sale")
    review = {
        "review_version": 4,
        "window_start": SESSIONS[0].isoformat(), "window_end": SESSIONS[-1].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review",
        "dividend_coverage_complete": True, "dividend_source_approval_ref": "dividend-review",
        "special_action_coverage_complete": True, "special_source_approval_ref": "special-review",
        "exclusions": [], "special_exclusions": [], "same_day_resolutions": [],
        "pure_share_zero_cash_resolutions": [] if cash is not None else [{
            "instrument": "688466.XSHG", "ex_date": SESSIONS[1].isoformat(),
            "source_record_id": source_id,
            "expected_cash_div_after_tax_per_share": 0,
            "expected_stock_div_per_share": 0.2,
            "issuer_notice_date": "2026-01-02",
            "source_document_path": "sources/bonus-notice.pdf",
            "source_document_sha256": file_sha256_bytes(notice.read_bytes()),
        }],
    }
    review_path = tmp_path / "corporate-action-review-v4.json"
    review_path.write_text(json.dumps(review), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    with pytest.raises(ContractError, match="bonus-share tax"):
        module._corporate_action_events_frame(
            dividend_root, SESSIONS[0], SESSIONS[-1], SESSIONS, review_path,
        )
    _canonical_bars(tmp_path, SESSIONS)
    for session in SESSIONS:
        path = tmp_path / "canonical/bars_daily/v2" / f"date={session}" / "data.parquet"
        bars = pd.read_parquet(path)
        bars["adj_factor"] = 1.0
        bars.to_parquet(path, index=False)
        _reseal_canonical_bars(tmp_path, session)
    published = subprocess.run(
        [sys.executable, str(SCRIPT), "--data-root", str(tmp_path),
         "--dividend-root", str(dividend_root), "--contract-version", "5",
         "--corporate-action-review-json", str(review_path),
         "--start", SESSIONS[0].isoformat(), "--end", SESSIONS[-1].isoformat()],
        capture_output=True, text=True,
    )
    assert published.returncode == 0, published.stderr
    binding = json.loads(published.stdout)["bindings"]["corporate_action_binding"]
    market = BacktestMarketDatasetStore(tmp_path)
    manifest = market.read_manifest_by(
        binding["dataset_generation_id"], dataset_type="corporate_action_events",
    )
    assert manifest["dataset_version"] == "6.0.0"
    assert market.read_frame(
        binding["dataset_generation_id"], binding["data_checksum_sha256"],
        dataset_type="corporate_action_events",
    ).event_type.eq("dividend").sum() == 1


def test_v4_rejects_unexplained_adjustment_factor_change_before_publication(tmp_path: Path) -> None:
    """A missing vendor dividend cannot be certified by a coverage boolean alone."""
    _canonical_bars(tmp_path, SESSIONS)
    directory = tmp_path / "canonical" / "bars_daily" / "v2"
    for index, session in enumerate(SESSIONS):
        path = directory / f"date={session.isoformat()}" / "data.parquet"
        frame = pd.read_parquet(path)
        frame["adj_factor"] = 1.0
        if index == 1:
            frame.loc[frame["instrument"] == "600000.XSHG", "adj_factor"] = 1.03
        if index == 2:
            frame.loc[frame["instrument"] == "600000.XSHG", "adj_factor"] = 1.03
        frame.to_parquet(path, index=False)
        _reseal_canonical_bars(tmp_path, session)
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    panel = pd.DataFrame([
        {"event_type": "dividend_coverage", "instrument": "__DIVIDEND_COVERAGE__",
         "ex_date": None},
        {"event_type": "rights_issue_coverage", "instrument": "__RIGHTS_COVERAGE__",
         "ex_date": None},
    ])
    with pytest.raises(ContractError, match="unexplained adjustment-factor change.*600000.XSHG"):
        module._validate_adjustment_event_coverage(tmp_path, SESSIONS, panel)

    panel.loc[len(panel)] = {"event_type": "dividend", "instrument": "600000.XSHG",
                             "ex_date": SESSIONS[1].isoformat()}
    module._validate_adjustment_event_coverage(tmp_path, SESSIONS, panel)

    # An ex-date during a suspension may only be visible in a later bar.
    panel.loc[2, "ex_date"] = SESSIONS[1].isoformat()
    first = directory / f"date={SESSIONS[1].isoformat()}" / "data.parquet"
    frame = pd.read_parquet(first)
    frame = frame.loc[frame["instrument"] != "600000.XSHG"]
    frame.to_parquet(first, index=False)
    _reseal_canonical_bars(tmp_path, SESSIONS[1])
    module._validate_adjustment_event_coverage(tmp_path, SESSIONS, panel)


def test_adjustment_scope_ignores_names_outside_the_reviewed_universe(tmp_path: Path) -> None:
    _canonical_bars(tmp_path, SESSIONS)
    directory = tmp_path / "canonical" / "bars_daily" / "v2"
    for session in SESSIONS:
        path = directory / f"date={session.isoformat()}" / "data.parquet"
        frame = pd.read_parquet(path)
        frame["adj_factor"] = 1.0
        frame.to_parquet(path, index=False)
        _reseal_canonical_bars(tmp_path, session)
    path = (
        directory
        / f"date={SESSIONS[1].isoformat()}" / "data.parquet"
    )
    frame = pd.read_parquet(path)
    frame.loc[frame["instrument"].eq("600000.XSHG"), "adj_factor"] = float("nan")
    frame.to_parquet(path, index=False)
    _reseal_canonical_bars(tmp_path, SESSIONS[1])
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    panel = pd.DataFrame([
        {"event_type": "dividend_coverage", "instrument": "__DIVIDEND_COVERAGE__"},
        {"event_type": "rights_issue_coverage", "instrument": "__RIGHTS_COVERAGE__"},
    ])
    module._validate_adjustment_event_coverage(
        tmp_path, SESSIONS, panel, scope_instruments={"600519.XSHG"},
    )
    with pytest.raises(ContractError, match="invalid adjustment factor for 600000.XSHG"):
        module._validate_adjustment_event_coverage(
            tmp_path, SESSIONS, panel, scope_instruments={"600000.XSHG"},
        )


def test_corporate_action_scope_keeps_coverage_markers_and_drops_external_names() -> None:
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    frame = pd.DataFrame([
        {"event_type": "dividend", "instrument": "600000.XSHG"},
        {"event_type": "dividend", "instrument": "920751.XBSE"},
        {"event_type": "special_action_exclusion", "instrument": "900901.XSHG"},
        {"event_type": "dividend_coverage", "instrument": "__DIVIDEND_COVERAGE__"},
    ])
    scoped = module._scope_corporate_actions(frame, {"600000.XSHG"})
    assert scoped["instrument"].tolist() == ["600000.XSHG", "__DIVIDEND_COVERAGE__"]


def test_reviewed_precision_edit_only_covers_its_exact_factor_pair(tmp_path: Path) -> None:
    _canonical_bars(tmp_path, SESSIONS)
    directory = tmp_path / "canonical" / "bars_daily" / "v2"
    for index, session in enumerate(SESSIONS):
        path = directory / f"date={session.isoformat()}" / "data.parquet"
        frame = pd.read_parquet(path)
        frame["adj_factor"] = 1.0
        if index >= 1:
            frame.loc[frame["instrument"].eq("600000.XSHG"), "adj_factor"] = 1.001
        frame.to_parquet(path, index=False)
        _reseal_canonical_bars(tmp_path, session)
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    panel = pd.DataFrame([
        {"event_type": "dividend_coverage", "instrument": "__DIVIDEND_COVERAGE__"},
        {"event_type": "rights_issue_coverage", "instrument": "__RIGHTS_COVERAGE__"},
    ])
    exact = {("600000.XSHG", SESSIONS[0].isoformat(), SESSIONS[1].isoformat())}
    module._validate_adjustment_event_coverage(
        tmp_path, SESSIONS, panel, precision_changes=exact,
    )
    wrong = {("600000.XSHG", SESSIONS[0].isoformat(), SESSIONS[2].isoformat())}
    with pytest.raises(ContractError, match="unexplained adjustment-factor change"):
        module._validate_adjustment_event_coverage(
            tmp_path, SESSIONS, panel, precision_changes=wrong,
        )


def test_v4_main_blocks_missing_action_before_any_dataset_publish(tmp_path: Path) -> None:
    _canonical_bars(tmp_path, SESSIONS)
    for session in SESSIONS:
        path = tmp_path / "canonical" / "bars_daily" / "v2" / f"date={session}" / "data.parquet"
        frame = pd.read_parquet(path)
        frame["adj_factor"] = 1.0
        if session > SESSIONS[0]:
            frame.loc[frame["instrument"] == "600000.XSHG", "adj_factor"] = 1.03
        frame.to_parquet(path, index=False)
        _reseal_canonical_bars(tmp_path, session)
    review = tmp_path / "corporate-action-review.json"
    review.write_text(json.dumps({
        "window_start": SESSIONS[0].isoformat(), "window_end": SESSIONS[-1].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review",
        "dividend_coverage_complete": True, "dividend_source_approval_ref": "dividend-review",
        "exclusions": [],
    }), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--data-root", str(tmp_path),
         "--dividend-root", str(tmp_path / "dividend-store"),
         "--contract-version", "4", "--rights-issue-exclusions-json", str(review),
         "--start", SESSIONS[0].isoformat(), "--end", SESSIONS[-1].isoformat()],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "unexplained adjustment-factor change for 600000.XSHG" in result.stderr
    assert not (tmp_path / "backtest_market_data").exists()


def test_v4_factor_check_accepts_source_event_with_pre_window_record_date(tmp_path: Path) -> None:
    from uq.contracts.dividend_events import DividendEventStore

    _canonical_bars(tmp_path, SESSIONS)
    for session in SESSIONS:
        path = tmp_path / "canonical" / "bars_daily" / "v2" / f"date={session}" / "data.parquet"
        frame = pd.read_parquet(path)
        frame["adj_factor"] = 1.0
        if session > SESSIONS[0]:
            frame.loc[frame.instrument.eq("600000.XSHG"), "adj_factor"] = 1.03
        frame.to_parquet(path, index=False)
        _reseal_canonical_bars(tmp_path, session)
    dividend_root = tmp_path / "dividend-store"
    DividendEventStore(dividend_root).publish(
        ann_date=dt.date(2026, 1, 2), source="test:dividend",
        source_fetched_at=dt.datetime(2026, 1, 2, 9, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        frame=pd.DataFrame([{
            "ts_code": "600000.SH", "end_date": "2025-12-31", "div_proc": "实施",
            "ann_date": "2026-01-02", "imp_ann_date": "2026-01-02",
            "record_date": "2026-01-02", "ex_date": SESSIONS[1].isoformat(),
            "pay_date": SESSIONS[2].isoformat(), "div_listdate": None,
            "cash_div": 0.1, "cash_div_tax": 0.1, "stk_div": 0.0,
            "stk_bo_rate": 0.0, "stk_co_rate": 0.0,
        }]),
    )
    review = tmp_path / "corporate-action-review.json"
    review.write_text(json.dumps({
        "window_start": SESSIONS[0].isoformat(), "window_end": SESSIONS[-1].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review",
        "dividend_coverage_complete": True, "dividend_source_approval_ref": "dividend-review",
        "exclusions": [],
    }), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--data-root", str(tmp_path),
         "--dividend-root", str(dividend_root),
         "--contract-version", "4", "--rights-issue-exclusions-json", str(review),
         "--start", SESSIONS[0].isoformat(), "--end", SESSIONS[-1].isoformat()],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    manifest = json.loads(result.stdout)
    assert manifest["row_counts"]["corporate_action_events"] == 2


@pytest.mark.parametrize(
    ("stock_total", "bonus_rate", "capitalization_rate", "expected_error"),
    [(0.0, None, None, None), (0.0, 0.1, None, "incomplete or inconsistent"),
     (0.4, 0.4, None, "bonus-share tax"),
     (0.4, 0.2, 0.1, "incomplete or inconsistent"),
     (0.4, None, None, "incomplete or inconsistent"),
     (0.4, None, 0.2, "incomplete or inconsistent"),
     (0.4, None, 0.4, None)],
)
def test_v4_reconciles_explicit_stock_total_with_optional_components(
    tmp_path: Path, stock_total: float, bonus_rate: float | None,
    capitalization_rate: float | None, expected_error: str | None,
) -> None:
    from uq.contracts.dividend_events import DividendEventStore

    announcement = dt.date(2026, 1, 2)
    root = tmp_path / "dividends"
    DividendEventStore(root).publish(
        ann_date=announcement, source="test:dividend",
        source_fetched_at=dt.datetime(2026, 1, 2, 9, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        frame=pd.DataFrame([{
            "ts_code": "600000.SH", "end_date": "2025-12-31", "div_proc": "实施",
            "ann_date": announcement.isoformat(), "imp_ann_date": announcement.isoformat(),
            "record_date": SESSIONS[0].isoformat(), "ex_date": SESSIONS[1].isoformat(),
            "pay_date": SESSIONS[2].isoformat(),
            "div_listdate": SESSIONS[2].isoformat(),
            "cash_div": 0.1, "cash_div_tax": 0.1, "stk_div": stock_total,
            "stk_bo_rate": bonus_rate, "stk_co_rate": capitalization_rate,
        }]),
    )
    review = tmp_path / "review.json"
    review.write_text(json.dumps({
        "window_start": SESSIONS[0].isoformat(), "window_end": SESSIONS[-1].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-test",
        "dividend_coverage_complete": True, "dividend_source_approval_ref": "dividend-test",
        "exclusions": [],
    }), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if expected_error is not None:
        with pytest.raises(ContractError, match=expected_error):
            module._corporate_action_events_frame(root, SESSIONS[0], SESSIONS[-1], SESSIONS, review)
        return
    panel = module._corporate_action_events_frame(root, SESSIONS[0], SESSIONS[-1], SESSIONS, review)
    dividends = panel.loc[panel.event_type.eq("dividend")]
    assert len(dividends) == 1
    assert dividends.iloc[0]["stock_div_per_share"] == stock_total
    assert dividends.iloc[0]["cash_div_after_tax"] == 0.1


@pytest.mark.parametrize("missing_ex_date", [None, float("nan")])
def test_v4_rejects_implemented_dividend_with_missing_ex_date(
    tmp_path: Path, missing_ex_date,
) -> None:
    from uq.contracts.dividend_events import DividendEventStore

    announcement = dt.date(2026, 1, 2)
    root = tmp_path / "dividend-store"
    DividendEventStore(root).publish(
        ann_date=announcement, source="test:dividend",
        source_fetched_at=dt.datetime(2026, 1, 2, 9, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        frame=pd.DataFrame([{
            "ts_code": "600000.SH", "end_date": "2025-12-31", "div_proc": "实施",
            "ex_date": missing_ex_date, "record_date": "2026-01-05", "pay_date": "2026-01-07",
            "div_listdate": None, "cash_div": 0.02, "cash_div_tax": 0.02,
            "stk_div": 0.0, "stk_bo_rate": 0.0, "stk_co_rate": 0.0,
            "ann_date": announcement.isoformat(), "imp_ann_date": announcement.isoformat(),
        }]),
    )
    review = tmp_path / "corporate-action-review.json"
    review.write_text(json.dumps({
        "window_start": SESSIONS[0].isoformat(), "window_end": SESSIONS[2].isoformat(),
        "coverage_complete": True, "source_approval_ref": "rights-review",
        "dividend_coverage_complete": True, "dividend_source_approval_ref": "dividend-review",
        "exclusions": [],
    }), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("publish_backtest_market_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(ContractError, match="lacks ex_date"):
        module._corporate_action_events_frame(root, SESSIONS[0], SESSIONS[2], SESSIONS, review)
