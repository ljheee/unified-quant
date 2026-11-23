from __future__ import annotations

import json
import shutil
from datetime import date, timedelta

import pandas as pd
import pytest

from uq.errors import ContractError
from uq.evaluation.label_audit import audit_label_legs
from uq.research_chain.owning_contracts import BacktestMarketDatasetStore
from tests.test_build_label_sets import (
    DATES, _delisting_cli_args, _patch_listing_dates, _publish_bars, module,
)


def _publish_governed_calendar(root, *, declared_start=None):
    sessions = [day.date().isoformat() for day in DATES]
    frame = pd.DataFrame({"date": sessions, "instrument": ["CALENDAR"] * len(sessions)})
    return BacktestMarketDatasetStore(root).publish(
        frame,
        dataset_type="calendar",
        window_start=declared_start or date.fromisoformat(sessions[0]),
        window_end=date.fromisoformat(sessions[-1]),
        sources={"fixture": "independent-governed-calendar"},
        producer="test-label-audit",
    )


def test_raw_input_reproduces_labels_and_measures_nonzero_unexecutable_entry_leg(tmp_path, monkeypatch):
    bars = tmp_path / 'bars'
    labels = tmp_path / 'labels'
    calendar_root = tmp_path / 'calendar-store'
    _publish_bars(bars, open_offset=.2)
    _patch_listing_dates(monkeypatch)
    publication = tmp_path / 'publication.json'
    calendar = _publish_governed_calendar(
        calendar_root, declared_start=date.fromisoformat(DATES[0].date().isoformat()) - timedelta(days=1)
    )
    module.main(['--bars-root', str(bars), '--label-root', str(labels), '--start', DATES[0].date().isoformat(),
                 '--end', DATES[-1].date().isoformat(), '--combined', '--out', str(publication)]
                + _delisting_cli_args(tmp_path) + [
                    '--calendar-root', str(calendar_root), '--calendar-generation', calendar['generation_id'],
                    '--calendar-checksum', calendar['data_checksum_sha256'],
                ])
    generation = json.loads(publication.read_text())['records'][0]['label_generation_id']
    listing_snapshot_id = json.loads(publication.read_text())[
        'eligibility']['listing_date_snapshot']['generation_id'
    ]
    audit = audit_label_legs(
        bars, labels, generation, DATES[0].date().isoformat(), DATES[-1].date().isoformat(),
        calendar_root=calendar_root,
        calendar_generation_id=calendar['generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
    )
    assert audit['published_label_rows'] == 24
    assert audit['non_null_labels_reproduced'] == 14
    assert audit['entry_gap']['rows'] == 14
    assert audit['entry_gap']['label_minus_open_entry_close_exit']['mean'] == pytest.approx(-.009805510377790918)
    assert audit['full_open_leg']['rows'] == 12
    assert audit['delisting_visibility']['null_label_rows_before_global_five_session_tail'] == 0
    assert audit['delisting_visibility']['label_listing_date_snapshot_generation_id'] == listing_snapshot_id
    assert audit['pit_delisting_completeness_certified'] is False
    assert audit['record_version'] == 2
    assert audit['raw_sessions_match_governed_calendar'] is True
    assert audit['calendar_binding']['session_set_sha256']
    assert audit['calendar_binding']['store_root'] == str(calendar_root)
    path = bars / 'canonical/bars_daily/v2' / f"date={DATES[1].date().isoformat()}" / 'data.parquet'
    with path.open('ab') as stream:
        stream.write(b'tampered')
    with pytest.raises(ContractError, match='checksum'):
        audit_label_legs(
            bars, labels, generation, DATES[0].date().isoformat(), DATES[-1].date().isoformat(),
            calendar_root=calendar_root,
            calendar_generation_id=calendar['generation_id'],
            calendar_checksum_sha256=calendar['data_checksum_sha256'],
        )


def test_audit_rejects_an_interior_raw_partition_missing_from_the_governed_calendar(tmp_path, monkeypatch):
    bars = tmp_path / 'bars'
    labels = tmp_path / 'labels'
    _publish_bars(bars, open_offset=.2)
    _patch_listing_dates(monkeypatch)
    publication = tmp_path / 'publication.json'
    calendar = _publish_governed_calendar(bars)
    module.main(['--bars-root', str(bars), '--label-root', str(labels), '--start', DATES[0].date().isoformat(),
                 '--end', DATES[-1].date().isoformat(), '--combined', '--out', str(publication)]
                + _delisting_cli_args(tmp_path) + [
                    '--calendar-root', str(bars), '--calendar-generation', calendar['generation_id'],
                    '--calendar-checksum', calendar['data_checksum_sha256'],
                ])
    generation = json.loads(publication.read_text())['records'][0]['label_generation_id']
    missing_day = DATES[4].date().isoformat()
    shutil.rmtree(bars / 'canonical/bars_daily/v2' / f'date={missing_day}')

    with pytest.raises(ContractError, match='exactly match the governed calendar'):
        audit_label_legs(
            bars, labels, generation, DATES[0].date().isoformat(), DATES[-1].date().isoformat(),
            calendar_generation_id=calendar['generation_id'],
            calendar_checksum_sha256=calendar['data_checksum_sha256'],
        )


def test_audit_refuses_missing_v2_quality_report(tmp_path, monkeypatch):
    bars = tmp_path / 'bars'
    labels = tmp_path / 'labels'
    _publish_bars(bars)
    _patch_listing_dates(monkeypatch)
    calendar = _publish_governed_calendar(bars)
    publication = tmp_path / 'publication.json'
    module.main([
        '--bars-root', str(bars), '--label-root', str(labels),
        '--start', DATES[0].date().isoformat(), '--end', DATES[-1].date().isoformat(),
        '--combined', '--out', str(publication),
    ] + _delisting_cli_args(tmp_path) + [
        '--calendar-root', str(bars), '--calendar-generation', calendar['generation_id'],
        '--calendar-checksum', calendar['data_checksum_sha256'],
    ])
    generation = json.loads(publication.read_text())['records'][0]['label_generation_id']
    first = bars / 'canonical/bars_daily/v2' / f'date={DATES[0].date().isoformat()}'
    manifest = json.loads((first / 'manifest.json').read_text())
    shutil.rmtree(bars / 'reports/canonical_v2' / manifest['generation_id'])
    with pytest.raises(ContractError, match='missing quality report'):
        audit_label_legs(
            bars, labels, generation, DATES[0].date().isoformat(), DATES[-1].date().isoformat(),
            calendar_generation_id=calendar['generation_id'],
            calendar_checksum_sha256=calendar['data_checksum_sha256'],
        )


def test_audit_ignores_unselected_instrument_with_missing_factor(tmp_path, monkeypatch):
    bars = tmp_path / 'bars'
    labels = tmp_path / 'labels'
    _publish_bars(bars, null_adjustment_instruments={'000001.XSHE'})
    _patch_listing_dates(monkeypatch)
    calendar = _publish_governed_calendar(bars)
    publication = tmp_path / 'publication.json'
    module.main([
        '--bars-root', str(bars), '--label-root', str(labels),
        '--start', DATES[0].date().isoformat(), '--end', DATES[-1].date().isoformat(),
        '--instrument', '600000.XSHG', '--out', str(publication),
    ] + _delisting_cli_args(tmp_path) + [
        '--calendar-root', str(bars), '--calendar-generation', calendar['generation_id'],
        '--calendar-checksum', calendar['data_checksum_sha256'],
    ])
    generation = json.loads(publication.read_text())['records'][0]['label_generation_id']
    result = audit_label_legs(
        bars, labels, generation, DATES[0].date().isoformat(), DATES[-1].date().isoformat(),
        calendar_generation_id=calendar['generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
    )
    assert result['published_label_rows'] == len(DATES)
    assert result['raw_sessions_match_governed_calendar'] is True


def test_audit_rejects_a_non_null_label_whose_instrument_grid_skips_a_governed_session(
    tmp_path, monkeypatch
):
    bars = tmp_path / 'bars'
    labels = tmp_path / 'labels'
    instrument = '600000.XSHG'
    missing_day = DATES[4].date().isoformat()
    _publish_bars(
        bars,
        instruments=(instrument,),
        open_offset=.2,
        skip_pairs={(instrument, missing_day)},
    )
    _patch_listing_dates(monkeypatch)
    publication = tmp_path / 'publication.json'
    calendar = _publish_governed_calendar(bars)
    module.main([
        '--bars-root', str(bars), '--label-root', str(labels),
        '--start', DATES[0].date().isoformat(), '--end', DATES[-1].date().isoformat(),
        '--instrument', instrument, '--out', str(publication),
    ] + _delisting_cli_args(tmp_path) + [
        '--calendar-root', str(bars), '--calendar-generation', calendar['generation_id'],
        '--calendar-checksum', calendar['data_checksum_sha256'],
    ])
    generation = json.loads(publication.read_text())['records'][0]['label_generation_id']
    audit = audit_label_legs(
        bars, labels, generation, DATES[0].date().isoformat(), DATES[-1].date().isoformat(),
        calendar_generation_id=calendar['generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
    )
    assert audit['non_null_labels_reproduced'] == 2
