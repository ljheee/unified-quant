"""Regression tests for scripts/build_label_sets.py.

The label set was the last pre-model family with no production publisher. These
lock what the entry point must guarantee: the binding it stamps satisfies the
closed label_set.v1 contract, the frame it hands the builder is the one the
builder's own checksum describes (so the checksum the builder verifies is the
checksum the caller computed), and a window that cannot label is refused.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from uq.contracts.artifacts import QualityReportStore
from uq.contracts.canonical_v2 import CanonicalV2Store, file_sha256_bytes
from uq.contracts.index_membership import IndexMembershipStore
from uq.contracts.model_layer import sha256_json
from uq.contracts.schema import load_schema
from uq.contracts.tushare_dependency import TushareDependencyStore
from uq.errors import ContractError
from uq.research_chain.owning_contracts import LabelStore
from uq.research_chain.owning_contracts import BacktestMarketDatasetStore

_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "build_label_sets", _ROOT / "scripts" / "build_label_sets.py"
)
module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(module)

DATES = pd.bdate_range("2026-01-05", periods=12)
INSTRUMENTS = ("600000.XSHG", "000001.XSHE")


def _publish_bars(
    root: Path,
    instruments=INSTRUMENTS,
    listing_dates=None,
    open_offset=0.1,
    skip_pairs=(),
    null_adjustment_instruments=(),
):
    schema = load_schema("config/schemas/bars_daily.v2.yaml")
    rows = []
    for index, instrument in enumerate(instruments):
        for position, day in enumerate(DATES):
            if (instrument, day.date().isoformat()) in skip_pairs:
                continue
            close = 10.0 + position * 0.1 + index
            rows.append({
                "instrument": instrument, "session_date": day,
                "open": close - open_offset, "high": close + 0.2, "low": close - 0.2,
                "close": close, "volume": 10000.0, "amount": 100000.0,
                "status": "trading", "limit_up": close * 1.1, "limit_down": close * 0.9,
                "adj_factor": float("nan") if instrument in null_adjustment_instruments else 1.0,
            })
    frame = pd.DataFrame(rows)
    store = CanonicalV2Store(root)
    for day in DATES:
        part = frame[frame["session_date"] == day]
        generation = store.prepare_generation(schema, day.date(), part, {}, {})
        report = {
            "report_version": 1, "binding_type": "canonical_v2",
            "bound_generation_id": generation, "policy": "reject_all", "status": "passed",
            "checks": [{"name": "coverage", "threshold": 0, "observed": 0,
                        "level": "error", "result": "passed"}],
            "errors": [], "warnings": [],
        }
        directory = QualityReportStore().save(root, report)
        store.publish(schema, day.date(), part, {}, {},
                      quality_checksum=file_sha256_bytes((directory / "report.json").read_bytes()))
    return schema


def _patch_listing_dates(monkeypatch, listing_dates=None):
    defaults = {instrument: date(2010, 1, 4) for instrument in INSTRUMENTS}
    if listing_dates is not None:
        defaults.update(listing_dates)
    monkeypatch.setattr(module, "_listing_dates", lambda instruments: defaults)


def _delisting_cli_args(tmp_path, delisting_dates=None):
    rows = []
    for instrument, day in (delisting_dates or {}).items():
        number, exchange = instrument.split(".")
        suffix = {"XSHG": "SH", "XSHE": "SZ", "XBSE": "BJ"}[exchange]
        rows.append({"ts_code": f"{number}.{suffix}", "list_status": "D",
                     "delist_date": day.strftime("%Y%m%d")})
    if not rows:
        rows.append({"ts_code": "999999.SZ", "list_status": "D", "delist_date": "20991231"})
    store = TushareDependencyStore(tmp_path / "source")
    manifest = store.publish(
        "stock_basic",
        query={"list_status": "D", "fields": "ts_code,list_status,delist_date"},
        source_fetched_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        frame=pd.DataFrame(rows, columns=["ts_code", "list_status", "delist_date"]),
    )
    return ["--delisting-snapshot-root", str(tmp_path / "source"),
            "--delisting-snapshot-generation", manifest["generation_id"]]


def _calendar_cli_args(tmp_path):
    sessions = [day.date().isoformat() for day in DATES]
    frame = pd.DataFrame({"date": sessions, "instrument": ["CALENDAR"] * len(sessions)})
    manifest = BacktestMarketDatasetStore(tmp_path / "market").publish(
        frame,
        dataset_type="calendar",
        window_start=DATES[0].date(),
        window_end=DATES[-1].date(),
        sources={"fixture": "independent-test-calendar"},
        producer="test-build-label-sets",
    )
    return [
        "--calendar-root", str(tmp_path / "market"),
        "--calendar-generation", manifest["generation_id"],
        "--calendar-checksum", manifest["data_checksum_sha256"],
    ]


def _run(tmp_path, monkeypatch, *, start="2026-01-05", end="2026-01-20", instrument=None,
         listing_dates=None, combined=False, delisting_dates=None, mutate_bars=None,
         null_adjustment_instruments=(), extra_args=()):
    bars_root = tmp_path / "bars"
    _publish_bars(bars_root, null_adjustment_instruments=null_adjustment_instruments)
    if mutate_bars is not None:
        mutate_bars(bars_root)
    _patch_listing_dates(monkeypatch, listing_dates)
    out = tmp_path / "report.json"
    argv = [
        "--bars-root", str(bars_root), "--label-root", str(tmp_path / "labels"),
        "--start", start, "--end", end, "--out", str(out),
    ]
    argv += _delisting_cli_args(tmp_path, delisting_dates)
    argv += _calendar_cli_args(tmp_path)
    if instrument is not None:
        argv += ["--instrument", instrument]
    if combined:
        argv += ["--combined"]
    argv += list(extra_args)
    code = module.main(argv)
    report = json.loads(out.read_text()) if out.is_file() else None
    return code, report


def test_v2_label_publication_refuses_a_missing_bound_quality_report(tmp_path, monkeypatch):
    def remove_report(root: Path) -> None:
        first = root / "canonical/bars_daily/v2/date=2026-01-05/manifest.json"
        manifest = json.loads(first.read_text(encoding="utf-8"))
        shutil.rmtree(root / "reports/canonical_v2" / manifest["generation_id"])

    with pytest.raises(ContractError, match="missing quality report"):
        _run(tmp_path, monkeypatch, mutate_bars=remove_report)


def test_audited_membership_selects_only_bound_names_before_labeling(tmp_path, monkeypatch):
    membership_root = tmp_path / "membership"
    store = IndexMembershipStore(membership_root)
    store.publish(
        universe_id="csi-all", index_code="000985.CSI", source="test-index-weight",
        source_fetched_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        snapshot_date=date(2026, 1, 2), publish_lag_days=0,
        trading_days=[day.date() for day in DATES],
        members=pd.DataFrame({"instrument": ["600000.XSHG"]}),
    )
    manifest = store.read_manifest("csi-all", date(2026, 1, 2))
    audit = {
        "kind": "tushare_factor_source_coverage_audit", "record_version": 6,
        "year": 2026,
        "daily_coverage": [{"session_date": day.date().isoformat()} for day in DATES],
        "membership_coverage": {
            "membership_root": str(membership_root), "universe_id": "csi-all",
            "snapshots": {"2026-01-02": {
                "generation_id": manifest["generation_id"],
                "members_checksum_sha256": manifest["members_artifact"]["checksum_sha256"],
                "visible_from": manifest["visible_from"],
            }},
        },
    }
    audit["generation_id"] = sha256_json(audit)
    audit_path = tmp_path / "membership-audit.json"
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    code, report = _run(
        tmp_path, monkeypatch, combined=True,
        null_adjustment_instruments={"000001.XSHE"},
        extra_args=(
            "--membership-root", str(membership_root), "--universe-id", "csi-all",
            "--membership-audit-report", str(audit_path),
        ),
    )
    assert code == 0 and report["published"] == 1 and report["refused"] == 0
    assert report["instruments_considered"] == 1
    assert report["membership_selection"]["membership_audit_generations"]["2026"] == audit["generation_id"]


def test_publishes_one_label_set_per_instrument(tmp_path, monkeypatch):
    code, report = _run(tmp_path, monkeypatch)
    assert code == 0
    assert report["published"] == len(INSTRUMENTS)
    assert report["refused"] == 0
    # the horizon tail is null by contract, and that is reported rather than hidden
    for record in report["records"]:
        assert record["rows"] == len(DATES)
        assert record["null_labels"] == 5


def test_already_adjusted_input_is_rejected_before_label_or_source_publication(tmp_path):
    with pytest.raises(ContractError, match="expects raw bars_daily/v2"):
        module.main([
            "--bars-root", str(tmp_path / "bars"), "--label-root", str(tmp_path / "labels"),
            "--start", "2026-01-05", "--end", "2026-01-20",
            "--schema", str(_ROOT / "config/schemas/bars_adjusted.adjusted-v2.yaml"),
            "--out", str(tmp_path / "report.json"),
    ] + _delisting_cli_args(tmp_path) + _calendar_cli_args(tmp_path))
    assert not (tmp_path / "labels").exists()


def test_publishes_one_combined_label_set_for_the_whole_universe(tmp_path, monkeypatch):
    # A research request binds exactly one label set covering its whole universe
    # (`research_run_request_*.json` has a single `label_binding`, closed to
    # {family, generation_id, manifest_digest_sha256}). Per-instrument sets could
    # never be bound, so the entry point must be able to publish one combined set.
    build_sizes = []
    original_build = module.LabelBuilder.build_with_frame

    def count_builds(self, frame, *, upstream_bindings):
        build_sizes.append(len(frame))
        return original_build(self, frame, upstream_bindings=upstream_bindings)

    monkeypatch.setattr(module.LabelBuilder, "build_with_frame", count_builds)
    code, report = _run(tmp_path, monkeypatch, combined=True)
    assert code == 0
    assert build_sizes == [len(DATES) * len(INSTRUMENTS)]
    assert report["mode"] == "combined"
    assert report["published"] == 1
    assert report["refused"] == 0
    record, = report["records"]
    assert record["rows"] == len(DATES) * len(INSTRUMENTS)
    # the horizon tail is still null by contract, once per instrument
    assert record["null_labels"] == 5 * len(INSTRUMENTS)


def test_the_combined_set_reads_back_and_covers_every_instrument(tmp_path, monkeypatch):
    # The combined set is the shape the dataset stage merges against the factor
    # frame: one manifest, one identity, every instrument on every decision date.
    # A missing (instrument, decision_date) key would silently drop a training row
    # through `_merge_labels`' left join, so the grid must be complete here.
    _run(tmp_path, monkeypatch, combined=True)
    report = json.loads((tmp_path / "report.json").read_text())
    store = LabelStore(tmp_path / "labels")
    manifest, frame = store.read_frame(report["records"][0]["label_generation_id"])
    assert manifest["generation_id"] == report["records"][0]["label_generation_id"]
    assert len(frame) == len(DATES) * len(INSTRUMENTS)
    assert frame["instrument"].nunique() == len(INSTRUMENTS)
    assert not frame.duplicated(["instrument", "decision_date"]).any()
    # one adjusted-price binding, describing the whole window's bars frame
    (binding,) = manifest["upstream_adjusted_price_bindings"]
    assert len(binding["data_checksum_sha256"]) == 64


def test_combined_mode_refuses_before_any_frame_is_built(tmp_path, monkeypatch):
    # Combined mode collapses every instrument into one group, and `pd.concat`
    # raises on an empty sequence rather than recording a refusal. The selection
    # gates must therefore fire *before* the groups are built, so a combined run
    # over an empty selection is a configuration failure, not a raw ValueError.
    bars_root = tmp_path / "bars"
    _publish_bars(bars_root, instruments=INSTRUMENTS)
    _patch_listing_dates(monkeypatch)
    with pytest.raises(SystemExit, match="not present in the window's bars"):
        module.main([
            "--bars-root", str(bars_root), "--label-root", str(tmp_path / "labels"),
            "--start", "2026-01-05", "--end", "2026-01-20",
            "--instrument", "999999.XSHG", "--combined",
            "--out", str(tmp_path / "report.json"),
        ])


def test_combined_mode_publishes_nothing_when_an_eligibility_column_is_missing(tmp_path, monkeypatch):
    # The store is immutable, so a refuse-after-write would be unrecoverable. A
    # per-instrument absence must abort the whole combined run before the writer
    # opens its first directory -- `pd.concat` over a partially eligible frame is
    # exactly the case where one instrument's KeyError must not be swallowed.
    bars_root = tmp_path / "bars"
    _publish_bars(bars_root, instruments=INSTRUMENTS)
    listing = {instrument: date(2010, 1, 4) for instrument in INSTRUMENTS}
    monkeypatch.setattr(module, "_listing_dates", lambda instruments: listing)
    listing.pop("000001.XSHE")
    monkeypatch.setattr(module, "_listing_dates", lambda instruments: listing)
    with pytest.raises(ContractError, match="listing dates do not cover instruments"):
        module.main([
            "--bars-root", str(bars_root), "--label-root", str(tmp_path / "labels"),
            "--start", "2026-01-05", "--end", "2026-01-20", "--combined",
            "--out", str(tmp_path / "report.json"),
        ])
    assert not (tmp_path / "labels").exists()


def test_published_label_sets_read_back_through_the_governed_store(tmp_path, monkeypatch):
    _run(tmp_path, monkeypatch)
    store = LabelStore(tmp_path / "labels")
    report = json.loads((tmp_path / "report.json").read_text())
    for record in report["records"]:
        manifest, frame = store.read_frame(record["label_generation_id"])
        assert manifest["generation_id"] == record["label_generation_id"]
        assert len(frame) == record["rows"]
        assert list(frame.columns) == ["instrument", "decision_date", "label"]


def test_the_stamped_binding_satisfies_the_closed_contract(tmp_path, monkeypatch):
    # label_set.v1 closes the binding object: no `instrument` field and
    # `visible_cutoff` is required. Getting this wrong fails at publish time with a
    # schema message that does not name the caller.
    _run(tmp_path, monkeypatch)
    report = json.loads((tmp_path / "report.json").read_text())
    store = LabelStore(tmp_path / "labels")
    manifest, _ = store.read_frame(report["records"][0]["label_generation_id"])
    (binding,) = manifest["upstream_adjusted_price_bindings"]
    assert set(binding) == {
        "binding", "dataset", "schema_version", "partition_date",
        "generation_id", "data_checksum_sha256", "visible_cutoff",
    }
    assert binding["binding"] == "adjusted_price"


def test_the_binding_checksum_is_the_one_the_builder_verifies(tmp_path, monkeypatch):
    # The builder refuses a publish unless the binding's data_checksum_sha256 equals
    # the checksum it computes over the frame it was handed, so the caller must use
    # the same function (sha256_json over canonical JSON), not plain json.dumps.
    code, report = _run(tmp_path, monkeypatch)
    assert code == 0
    assert report["refused"] == 0


def test_an_instrument_without_a_listing_date_is_a_configuration_failure(tmp_path, monkeypatch):
    # The real `_listing_dates` is exercised (not patched out), with a security
    # master that does not cover the instrument: guessing a listing date would be a
    # silent point-in-time assumption about label eligibility.
    bars_root = tmp_path / "bars"
    _publish_bars(bars_root, instruments=("600000.XSHG",))
    live = pd.DataFrame({"ts_code": ["600000.SH"], "list_date": ["20100104"]})
    delisted = pd.DataFrame({"ts_code": [], "list_date": []})
    # Both statuses are fetched (a delisted name still needs its listing date), and
    # neither of them covers the instrument under test.
    monkeypatch.setattr(
        module.Tushare2kAdapter, "stock_basic",
        lambda self, *, list_status="L": live if list_status == "L" else delisted,
    )
    with pytest.raises(SystemExit, match="no listing date"):
        module._listing_dates(["600000.XSHG", "000001.XSHE"])


def test_a_delisted_instrument_still_gets_its_listing_date(monkeypatch):
    # A delisted name dropped by the default `L` filter would make a whole window
    # unlabellable for no reason: it still traded through the window, so its
    # decision dates are labelable. Measured case: 601989 (中国重工), absent under
    # L, present under D with list_date=20091216.
    live = pd.DataFrame({"ts_code": ["600000.SH"], "list_date": ["20100104"]})
    delisted = pd.DataFrame({"ts_code": ["601989.SH"], "list_date": ["20091216"]})
    monkeypatch.setattr(
        module.Tushare2kAdapter, "stock_basic",
        lambda self, *, list_status="L": live if list_status == "L" else delisted,
    )
    resolved = module._listing_dates(["600000.XSHG", "601989.XSHG"])
    assert resolved == {
        "600000.XSHG": date(2010, 1, 4),
        "601989.XSHG": date(2009, 12, 16),
    }


def test_a_live_row_wins_over_a_delisted_row_for_the_same_code(monkeypatch):
    # A code can appear in both sets if the provider is laggard; the listing date is
    # identical either way, so keep the live one deterministically.
    live = pd.DataFrame({"ts_code": ["600000.SH"], "list_date": ["19991110"]})
    delisted = pd.DataFrame({"ts_code": ["600000.SH"], "list_date": ["19991110"]})
    monkeypatch.setattr(
        module.Tushare2kAdapter, "stock_basic",
        lambda self, *, list_status="L": live if list_status == "L" else delisted,
    )
    assert module._listing_dates(["600000.XSHG"]) == {"600000.XSHG": date(1999, 11, 10)}


def test_an_unknown_instrument_filter_is_a_configuration_failure(tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="not present in the window's bars"):
        _run(tmp_path, monkeypatch, instrument="999999.XSHG")


def test_a_window_with_no_bars_is_refused(tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="no bars partitions"):
        _run(tmp_path, monkeypatch, start="2030-01-05", end="2030-01-20")


def _publish_bars_with_status(bars_root, statuses):
    """Canonical bars for `INSTRUMENTS` where `statuses` can vary per instrument."""
    schema = load_schema("config/schemas/bars_daily.v2.yaml")
    rows = []
    for index, instrument in enumerate(INSTRUMENTS):
        for position, day in enumerate(DATES):
            close = 10.0 + position * 0.1 + index
            rows.append({
                "instrument": instrument, "session_date": day,
                "open": close - 0.1, "high": close + 0.2, "low": close - 0.2,
                "close": close, "volume": 10000.0, "amount": 100000.0,
                "status": statuses[instrument], "limit_up": close * 1.1,
                "limit_down": close * 0.9, "adj_factor": 1.0,
            })
    frame = pd.DataFrame(rows)
    store = CanonicalV2Store(bars_root)
    for day in DATES:
        part = frame[frame["session_date"] == day]
        generation = store.prepare_generation(schema, day.date(), part, {}, {})
        report = {
            "report_version": 1, "binding_type": "canonical_v2",
            "bound_generation_id": generation, "policy": "reject_all", "status": "passed",
            "checks": [{"name": "coverage", "threshold": 0, "observed": 0,
                        "level": "error", "result": "passed"}],
            "errors": [], "warnings": [],
        }
        directory = QualityReportStore().save(bars_root, report)
        store.publish(schema, day.date(), part, {}, {},
                      quality_checksum=file_sha256_bytes((directory / "report.json").read_bytes()))
    return schema


def test_combined_mode_names_an_instrument_whose_eligibility_removes_every_row(tmp_path, monkeypatch):
    # `LabelBuilder` filters rows by eligibility *after* it computes the grid, so an
    # instrument that is ineligible on every date yields a zero-row label set. In
    # per-instrument mode that is a named refusal (the writer refuses an empty set);
    # concatenating the input frames first would drop the instrument silently while
    # the run still exits 0 -- a published universe quietly smaller than requested.
    bars_root = tmp_path / "bars"
    _publish_bars_with_status(bars_root, {
        "600000.XSHG": "trading", "000001.XSHE": "suspended",
    })
    _patch_listing_dates(monkeypatch)
    out = tmp_path / "report.json"
    code = module.main([
        "--bars-root", str(bars_root), "--label-root", str(tmp_path / "labels"),
        "--start", "2026-01-05", "--end", "2026-01-20", "--combined", "--out", str(out),
    ] + _delisting_cli_args(tmp_path) + _calendar_cli_args(tmp_path))
    report = json.loads(out.read_text())
    assert code == 1
    assert report["published"] == 1
    assert report["refused"] == 1
    assert report["refusals"] == [{
        "instrument": "000001.XSHE",
        "reason": "no eligible label rows after eligibility filtering",
    }]
    # and the published set really does not contain that instrument
    store = LabelStore(tmp_path / "labels")
    _manifest, frame = store.read_frame(report["records"][0]["label_generation_id"])
    assert frame["instrument"].unique().tolist() == ["600000.XSHG"]


def test_replays_exact_listing_mapping_without_vendor_access(tmp_path, monkeypatch):
    from uq.models.listing_snapshot import ListingDateSnapshotStore

    _, first = _run(tmp_path, monkeypatch, combined=True)
    snapshot_id = first['eligibility']['listing_date_snapshot']['generation_id']
    store = ListingDateSnapshotStore(tmp_path / 'labels')
    snapshot, _dates = store.read(snapshot_id)
    second_root = tmp_path / 'replayed-labels'
    ListingDateSnapshotStore(second_root).publish(_dates, source=snapshot['source'])

    def no_network(*args, **kwargs):
        raise AssertionError('replay attempted a live security-master call')

    monkeypatch.setattr(module, '_listing_dates', no_network)
    out = tmp_path / 'replay.json'
    assert module.main([
        '--bars-root', str(tmp_path / 'bars'), '--label-root', str(second_root),
        '--start', '2026-01-05', '--end', '2026-01-20', '--combined',
        '--listing-snapshot-generation', snapshot_id, '--out', str(out),
    ] + [
        '--delisting-snapshot-root', str(tmp_path / 'source'),
        '--delisting-snapshot-generation', first['eligibility']['delisting_snapshot']['generation_id'],
    ] + [
        '--calendar-root', str(tmp_path / 'market'),
        '--calendar-generation', first['eligibility']['calendar_binding']['generation_id'],
        '--calendar-checksum', first['eligibility']['calendar_binding']['data_checksum_sha256'],
    ]) == 0
    second = json.loads(out.read_text())
    assert first['records'] == second['records']
    assert second['eligibility']['listing_date_snapshot']['generation_id'] == snapshot_id


def test_label_publication_excludes_effective_delisting_date_and_pins_snapshot(tmp_path, monkeypatch):
    effective_date = DATES[6].date()
    code, report = _run(
        tmp_path, monkeypatch, combined=True,
        delisting_dates={"600000.XSHG": effective_date},
    )
    assert code == 0
    store = LabelStore(tmp_path / "labels")
    manifest, labels = store.read_frame(report["records"][0]["label_generation_id"])
    delisted_rows = labels[labels["instrument"] == "600000.XSHG"]
    assert delisted_rows["decision_date"].dt.date.max() == DATES[5].date()
    assert len(delisted_rows) == 6
    rules = manifest["eligibility"]["rules"]
    assert rules["delisting"] == "exclude_on_or_after_effective_delist_date"
    assert rules["listing_date_snapshot_generation_id"] == report["eligibility"]["listing_date_snapshot"]["generation_id"]
    assert rules["delisting_snapshot_generation_id"] == report["eligibility"]["delisting_snapshot"]["generation_id"]


def test_limit_price_equality_is_derived_as_an_ineligible_event():
    frame = pd.DataFrame({
        "instrument": ["600000.XSHG"] * 3,
        "session_date": DATES[:3],
        "open": [10.0, 10.0, 10.0], "high": [10.0, 10.0, 10.0],
        "low": [10.0, 10.0, 10.0], "close": [10.0, 10.0, 10.0],
        "volume": [1.0] * 3, "amount": [10.0] * 3, "status": ["trading"] * 3,
        "limit_up": [10.0, 11.0, 11.0], "limit_down": [9.0, 9.0, 10.0],
        "adj_factor": [1.0] * 3,
    })
    derived = module._eligibility_columns(
        frame, {"600000.XSHG": date(2010, 1, 4)}, {}
    )
    assert derived["limit_up"].tolist() == [True, False, False]
    assert derived["limit_down"].tolist() == [False, False, True]


def test_delisting_snapshot_skips_only_tushare_b_share_code_namespace():
    assert module._instrument_from_ts_code("T600018.SH") is None
    with pytest.raises(ContractError, match="invalid Tushare security code"):
        module._instrument_from_ts_code("not-a-code")


def test_partial_listing_snapshot_fails_before_label_publication(tmp_path, monkeypatch):
    from uq.errors import ContractError
    from uq.models.listing_snapshot import ListingDateSnapshotStore

    _publish_bars(tmp_path / 'bars')
    root = tmp_path / 'labels'
    snapshot = ListingDateSnapshotStore(root).publish(
        {'600000.XSHG': date(1999, 11, 10)}, source='test',
    )
    with pytest.raises(ContractError, match='does not cover instruments'):
        module.main([
            '--bars-root', str(tmp_path / 'bars'), '--label-root', str(root),
            '--start', '2026-01-05', '--end', '2026-01-20',
            '--listing-snapshot-generation', snapshot['generation_id'],
            '--out', str(tmp_path / 'report.json'),
        ])
    assert not (root / 'label_sets').exists()
