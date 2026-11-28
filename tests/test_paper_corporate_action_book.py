from __future__ import annotations

import copy
import hashlib
import json
from datetime import date

import pandas as pd
import pytest

from uq.backtest.corporate_actions import (
    ACTION_EVENT_COLUMNS, dividend_coverage_row, dividend_resolution_coverage_row,
    normalize_action_events, pure_share_cash_coverage_row,
    rights_issue_coverage_row, special_action_coverage_row,
    special_action_exclusion_row,
)
from uq.backtest.execution_facts import ExecutionFactsStore, facts_binding
from uq.contracts.gate_contracts import sha256_json
from uq.errors import ContractError
from uq.execution.corporate_action_book import PaperCorporateActionBook
from uq.execution.market_source import PublishedPaperV4MarketData
from uq.research_chain.owning_contracts import BacktestMarketDatasetStore
from tests.test_backtest_v5_domestic_individual_tax import DAYS as V5_DAYS, _v5_inputs

DAYS = ['2025-01-02', '2025-01-03', '2025-01-06', '2025-01-07', '2025-01-08']
EVENT_ID = 'a' * 64


def _panel(*, shares_per_share=.1):
    rows = [{
        'event_type': 'dividend', 'event_id': EVENT_ID, 'instrument': '600000.SH',
        'record_date': DAYS[0], 'ex_date': DAYS[1], 'pay_date': DAYS[3],
        'div_listdate': DAYS[4], 'cash_div_after_tax': .5,
        'stock_div_per_share': shares_per_share,
        'source_announcement_date': DAYS[0],
        'implementation_announcement_date': DAYS[0],
        'source_record_id': EVENT_ID, 'source_approval_ref': 'reviewed-test-event',
        'reason': 'implemented_dividend', 'window_start': None, 'window_end': None,
        'coverage_complete': None,
    }, rights_issue_coverage_row(start_date=DAYS[0], end_date=DAYS[-1],
                                 source_approval_ref='reviewed-test-rights'),
            dividend_coverage_row(start_date=DAYS[0], end_date=DAYS[-1],
                                  source_approval_ref='reviewed-test-dividends')]
    return pd.DataFrame(rows, columns=ACTION_EVENT_COLUMNS)


def _book(*, shares_per_share=.1, snapshot=None):
    panel = _panel(shares_per_share=shares_per_share)
    schedule = normalize_action_events(panel, start_date=DAYS[0], end_date=DAYS[-1],
                                       trading_dates=DAYS)
    return PaperCorporateActionBook(schedule, DAYS, panel_generation_id='b' * 64,
                                    panel_checksum_sha256='c' * 64, snapshot=snapshot)


def test_paper_book_reads_bound_event_and_calendar_panels(tmp_path):
    store = BacktestMarketDatasetStore(tmp_path)
    window = {'window_start': date.fromisoformat(DAYS[0]),
              'window_end': date.fromisoformat(DAYS[-1]),
              'sources': {'fixture': 'paper-v4'}, 'producer': 'test'}
    calendar = store.publish(pd.DataFrame({'date': DAYS, 'instrument': ['__calendar__'] * len(DAYS)}),
                             dataset_type='calendar', **window)
    actions = store.publish(_panel(), dataset_type='corporate_action_events', **window)
    kwargs = {
        'action_generation_id': actions['generation_id'],
        'action_checksum_sha256': actions['data_checksum_sha256'],
        'calendar_generation_id': calendar['generation_id'],
        'calendar_checksum_sha256': calendar['data_checksum_sha256'],
        'start_date': DAYS[0], 'end_date': DAYS[-1],
    }
    book = PaperCorporateActionBook.from_bound_panels(tmp_path, **kwargs)
    book.open_session(DAYS[0])
    state = book.close_session(DAYS[0], {'600000.SH': 10})['snapshot']
    assert PaperCorporateActionBook.from_bound_panels(
        tmp_path, **kwargs, snapshot=state).open_session(DAYS[1]
    )['pending_cash_receivable_cny'] == 5
    with pytest.raises(ContractError, match='checksum'):
        PaperCorporateActionBook.from_bound_panels(
            tmp_path, **{**kwargs, 'action_checksum_sha256': 'f' * 64})


def test_scoped_paper_book_discards_tax_review_events_outside_its_calendar(
    tmp_path, monkeypatch,
):
    store = BacktestMarketDatasetStore(tmp_path)
    window = {
        'window_start': date.fromisoformat(DAYS[0]),
        'window_end': date.fromisoformat(DAYS[-1]),
        'sources': {'fixture': 'paper-v5-scoped-tax'},
        'producer': 'test',
    }
    panel = _panel()
    panel.loc[panel['event_type'].eq('dividend'), 'instrument'] = '600000.XSHG'
    second = panel.loc[panel['event_type'].eq('dividend')].iloc[0].to_dict()
    second.update({
        'event_id': 'b' * 64,
        'source_record_id': 'b' * 64,
        'record_date': DAYS[3],
        'ex_date': DAYS[4],
        'pay_date': DAYS[4],
        'div_listdate': DAYS[4],
        'source_announcement_date': DAYS[2],
        'implementation_announcement_date': DAYS[2],
    })
    panel = pd.concat([
        panel,
        pd.DataFrame([second]),
        pd.DataFrame([
            special_action_coverage_row(
                start_date=DAYS[0], end_date=DAYS[-1],
                source_approval_ref='synthetic-special-review',
            ),
            dividend_resolution_coverage_row(
                start_date=DAYS[0], end_date=DAYS[-1],
                source_approval_ref='synthetic-cross-review',
                review_digest='c' * 64,
            ),
            pure_share_cash_coverage_row(
                start_date=DAYS[0], end_date=DAYS[-1],
                source_approval_ref='synthetic-pure-share-review',
                review_digest='d' * 64,
            ),
        ]),
    ], ignore_index=True)[ACTION_EVENT_COLUMNS]
    calendar = store.publish(
        pd.DataFrame({'date': DAYS, 'instrument': ['__calendar__'] * len(DAYS)}),
        dataset_type='calendar', **window,
    )
    action = store.publish(
        panel, dataset_type='corporate_action_events',
        dataset_version='6.0.0', **window,
    )

    review_root = tmp_path / 'tax-review'
    review_root.mkdir()
    notice = review_root / 'issuer.txt'
    notice.write_text('synthetic gross cash and bonus terms\n', encoding='utf-8')
    digest = hashlib.sha256(notice.read_bytes()).hexdigest()
    decisions = []
    for event in panel.loc[panel['event_type'].eq('dividend')].to_dict(orient='records'):
        decisions.append({
            'event_id': event['event_id'],
            'instrument': event['instrument'],
            'record_date': event['record_date'],
            'ex_date': event['ex_date'],
            'gross_cash_per_share': .5,
            'bonus_shares_per_share': .1,
            'bonus_face_value_cny': 1.,
            'issuer_notice_date': event['source_announcement_date'],
            'source_document_path': 'issuer.txt',
            'source_document_sha256': digest,
        })
    review_path = review_root / 'review.json'
    review_path.write_text(json.dumps({
        'review_version': 1,
        'account_class': 'domestic_individual_ordinary_a_share',
        'window_start': DAYS[0],
        'window_end': DAYS[-1],
        'event_panel_generation_id': action['generation_id'],
        'event_panel_checksum_sha256': action['data_checksum_sha256'],
        'source_approval_ref': 'synthetic-scoped-review',
        'decisions': decisions,
    }), encoding='utf-8')

    from uq.backtest import corporate_actions

    scoped_panel = panel.loc[
        panel['event_type'].ne('dividend') | panel['event_id'].eq(EVENT_ID)
    ].reset_index(drop=True)
    normalize = corporate_actions.normalize_action_events

    def scoped_normalize(_events, *, start_date, end_date, trading_dates):
        return normalize(
            scoped_panel, start_date=start_date, end_date=end_date,
            trading_dates=trading_dates,
        )

    monkeypatch.setattr(corporate_actions, 'normalize_action_events', scoped_normalize)
    book = PaperCorporateActionBook.from_bound_panels(
        tmp_path,
        action_generation_id=action['generation_id'],
        action_checksum_sha256=action['data_checksum_sha256'],
        calendar_generation_id=calendar['generation_id'],
        calendar_checksum_sha256=calendar['data_checksum_sha256'],
        start_date=DAYS[0], end_date=DAYS[-1],
        tax_review_path=review_path,
    )
    assert set(book.tax_review['events']) == {EVENT_ID}


@pytest.mark.parametrize("dataset_version", ["6.0.0", "7.0.0"])
def test_v5_paper_action_book_uses_reviewed_gross_cash_and_binds_tax_input(
    tmp_path, dataset_version,
):
    config, _prices, _facts, _events, review_path = _v5_inputs(
        tmp_path, dataset_version=dataset_version,
    )
    action = config['corporate_action_binding']
    calendar = config['calendar_binding']
    kwargs = {
        'action_generation_id': action['dataset_generation_id'],
        'action_checksum_sha256': action['data_checksum_sha256'],
        'calendar_generation_id': calendar['generation_id'],
        'calendar_checksum_sha256': calendar['checksum_sha256'],
        'start_date': V5_DAYS[0], 'end_date': V5_DAYS[-1],
    }
    with pytest.raises(ContractError, match='requires its issuer tax review'):
        PaperCorporateActionBook.from_bound_panels(tmp_path, **kwargs)
    book = PaperCorporateActionBook.from_bound_panels(
        tmp_path, **kwargs, tax_review_path=review_path,
    )
    assert book.open_session(V5_DAYS[0])['pending_cash_receivable_cny'] == 0.
    book.close_session(V5_DAYS[0], {'600000.XSHG': 100})
    book.open_session(V5_DAYS[1])
    book.close_session(V5_DAYS[1], {'600000.XSHG': 100})
    ex = book.open_session(V5_DAYS[2])
    assert ex['pending_cash_receivable_cny'] == 20.
    assert ex['pending_stock_receivable_shares'] == 50
    snapshot = book.close_session(V5_DAYS[2], {'600000.XSHG': 100})['snapshot']
    assert snapshot['record_version'] == 2
    assert snapshot['dividend_tax_review_binding'] == config['dividend_tax_review_binding']
    assert book.expected_closed_ledger()[0]['cash_receivable_cny'] == 20.
    restored = PaperCorporateActionBook.from_bound_panels(
        tmp_path, **kwargs, tax_review_path=review_path, snapshot=snapshot,
    )
    assert restored.open_session(V5_DAYS[3])['pending_cash_receivable_cny'] == 20.

    forged = copy.deepcopy(snapshot)
    forged['dividend_tax_review_binding']['review_sha256'] = 'f' * 64
    forged['checksum_sha256'] = sha256_json({
        key: value for key, value in forged.items() if key != 'checksum_sha256'
    })
    with pytest.raises(ContractError, match='snapshot version or panel binding mismatch'):
        PaperCorporateActionBook.from_bound_panels(
            tmp_path, **kwargs, tax_review_path=review_path, snapshot=forged,
        )


def test_v4_paper_market_source_uses_rights_exclusions_and_refuses_v1_binding(tmp_path):
    class CalendarPublisher:
        def list_partition_dates(self, family):
            assert family == 'trading_calendar_snapshot_v1'
            return [date.fromisoformat(DAYS[0])]

        def read_manifest(self, family, session):
            assert family == 'trading_calendar_snapshot_v1'
            assert session == date.fromisoformat(DAYS[0])
            return {'window_start': DAYS[0], 'window_end': DAYS[-1], 'session_dates': DAYS,
                    'generation_id': 'd' * 64, 'manifest_digest_sha256': 'e' * 64}

        def read_partition_frame(self, family, session, *, required_columns=None):
            assert required_columns == {'session_date'}
            return self.read_manifest(family, session), pd.DataFrame({'session_date': DAYS})

        def build_set_binding(self, family, *, window_start, window_end):
            return {'family': family, 'window_start': window_start.isoformat(),
                    'window_end': window_end.isoformat()}

    panel = _panel()
    rights = {
        'event_type': 'rights_issue_exclusion', 'instrument': '000001.SZ',
        'source_approval_ref': 'reviewed-test-rights', 'reason': 'unsupported_rights',
        'window_start': DAYS[0], 'window_end': DAYS[-1],
    }
    rights['event_id'] = sha256_json(rights)
    panel = pd.concat([panel, pd.DataFrame([{**rights, 'record_date': None, 'ex_date': None,
                                             'pay_date': None, 'div_listdate': None,
                                             'cash_div_after_tax': 0.0, 'stock_div_per_share': 0.0,
                                             'source_announcement_date': None,
                                             'implementation_announcement_date': None,
                                             'source_record_id': None, 'coverage_complete': None}])],
                      ignore_index=True)[ACTION_EVENT_COLUMNS]
    store = BacktestMarketDatasetStore(tmp_path)
    calendar = store.publish(
        pd.DataFrame({'date': DAYS, 'instrument': ['__calendar__'] * len(DAYS)}),
        dataset_type='calendar',
        window_start=date.fromisoformat(DAYS[0]), window_end=date.fromisoformat(DAYS[-1]),
        sources={'fixture': 'paper-v4-market'}, producer='test',
    )
    action = store.publish(
        panel, dataset_type='corporate_action_events',
        window_start=date.fromisoformat(DAYS[0]), window_end=date.fromisoformat(DAYS[-1]),
        sources={'fixture': 'paper-v4-market'}, producer='test',
    )
    fact_rows = [{
        'date': day, 'instrument': '000001.XSHE',
        'visible_at': day + 'T01:00:00+00:00',
        'board': 'main', 'is_st': False, 'suspended': False,
        'has_price_limit': True, 'limit_up': 11.0, 'limit_down': 9.0,
        'limit_reference_price': 10.0, 'raw_previous_close': 10.0,
        'buy_lot': 100, 'min_buy_shares': 100, 'sell_lot': 1,
        'industry': 'finance',
    } for day in DAYS]
    facts = facts_binding(ExecutionFactsStore(tmp_path).publish(
        pd.DataFrame(fact_rows), source_id='paper-v4-market-test',
        source_approval_ref='reviewed-test-facts',
    ))
    kwargs = {
        'window_start': date.fromisoformat(DAYS[0]),
        'window_end': date.fromisoformat(DAYS[-1]), 'action_root': tmp_path,
        'action_generation_id': action['generation_id'],
        'action_checksum_sha256': action['data_checksum_sha256'],
        'action_calendar_generation_id': calendar['generation_id'],
        'action_calendar_checksum_sha256': calendar['data_checksum_sha256'],
        'execution_facts_binding': facts,
    }
    market = PublishedPaperV4MarketData(CalendarPublisher(), **kwargs)
    assert market.corporate_action_excluded(date.fromisoformat(DAYS[1])) == {'000001.SZ'}
    special_panel = pd.concat([panel, pd.DataFrame([
        special_action_coverage_row(
            start_date=DAYS[0], end_date=DAYS[-1], source_approval_ref='special-review',
        ),
        special_action_exclusion_row(
            instrument='000002.SZ', ex_date=DAYS[1],
            source_announcement_date=DAYS[0], source_record_id='f' * 64,
            source_approval_ref='special-review', reason='bankruptcy_restructuring',
            start_date=DAYS[0], end_date=DAYS[-1],
        ),
    ], columns=ACTION_EVENT_COLUMNS)], ignore_index=True)[ACTION_EVENT_COLUMNS]
    special_manifest = store.publish(
        special_panel, dataset_type='corporate_action_events',
        window_start=date.fromisoformat(DAYS[0]), window_end=date.fromisoformat(DAYS[-1]),
        sources={'fixture': 'paper-v4-special'}, producer='test', dataset_version='3.0.0',
    )
    special_market = PublishedPaperV4MarketData(CalendarPublisher(), **{
        **kwargs,
        'action_generation_id': special_manifest['generation_id'],
        'action_checksum_sha256': special_manifest['data_checksum_sha256'],
    })
    assert special_market.corporate_action_excluded(date.fromisoformat(DAYS[1])) == {
        '000001.SZ', '000002.SZ',
    }
    assert market.v4_action_binding()['dataset_generation_id'] == action['generation_id']
    assert market.v4_action_calendar_binding()['dataset_generation_id'] == calendar['generation_id']
    assert market.bindings()['corporate_action_events'] == market.v4_action_binding()
    assert market.bindings()['action_calendar'] == market.v4_action_calendar_binding()
    assert market.bindings()['execution_facts'] == facts
    assert market.execution_fact(date.fromisoformat(DAYS[1]), '000001.XSHE')[
        'limit_reference_price'] == 10.0
    book = market.new_action_book()
    book.open_session(DAYS[0])
    book.close_session(DAYS[0], {'600000.SH': 10})
    assert book.open_session(DAYS[1])['pending_cash_receivable_cny'] == 5
    with pytest.raises(ContractError, match='requires the v2 paper contract'):
        market.corporate_action_binding(date.fromisoformat(DAYS[1]))
    with pytest.raises(ContractError, match='checksum'):
        PublishedPaperV4MarketData(CalendarPublisher(), **{**kwargs,
            'action_checksum_sha256': 'f' * 64})
    with pytest.raises(ContractError, match='checksum'):
        PublishedPaperV4MarketData(CalendarPublisher(), **{**kwargs,
            'action_calendar_checksum_sha256': 'f' * 64})
    with pytest.raises(ContractError, match='binding mismatch'):
        PublishedPaperV4MarketData(CalendarPublisher(), **{**kwargs,
            'execution_facts_binding': {**facts, 'data_checksum_sha256': 'f' * 64}})
    incomplete = store.publish(
        pd.DataFrame({'date': [DAYS[0], *DAYS[2:]],
                      'instrument': ['__calendar__'] * (len(DAYS) - 1)}),
        dataset_type='calendar',
        window_start=date.fromisoformat(DAYS[0]), window_end=date.fromisoformat(DAYS[-1]),
        sources={'fixture': 'paper-v4-incomplete-calendar'}, producer='test',
    )
    with pytest.raises(ContractError, match='calendar differs'):
        PublishedPaperV4MarketData(CalendarPublisher(), **{
            **kwargs,
            'action_calendar_generation_id': incomplete['generation_id'],
            'action_calendar_checksum_sha256': incomplete['data_checksum_sha256'],
        })


def test_paper_claims_cross_fold_boundary_and_settle_only_on_governed_days():
    book = _book()
    assert book.open_session(DAYS[0])['cash_available_delta_cny'] == 0
    closed = book.close_session(DAYS[0], {'600000.SH': 10})
    assert closed['ledger'][0]['eligible_record_shares'] == 10
    assert book.expected_closed_ledger() == closed['ledger']
    book = _book(snapshot=closed['snapshot'])
    ex = book.open_session(DAYS[1])
    assert ex['cash_available_delta_cny'] == 0
    assert ex['pending_cash_receivable_cny'] == 5
    assert ex['pending_stock_receivable_shares'] == 1
    assert ex['ledger'][0]['event'] == 'ex_date_receivable'
    state = book.close_session(DAYS[1], {'600000.SH': 0})['snapshot']
    assert book.expected_closed_ledger() == ex['ledger']
    assert state['cash_receivables'] == {EVENT_ID: 5.0}
    # The holding was sold after record date; its claims survive a fold reset.
    book = _book(snapshot=state)
    assert book.open_session(DAYS[2])['pending_cash_receivable_cny'] == 5
    book.close_session(DAYS[2], {})
    paid = book.open_session(DAYS[3])
    assert paid['cash_available_delta_cny'] == 5
    assert paid['pending_cash_receivable_cny'] == 0
    book.close_session(DAYS[3], {})
    assert book.expected_closed_ledger() == paid['ledger']
    listed = book.open_session(DAYS[4])
    assert listed['listed_t1_locked_shares'] == {'600000.SH': 1}
    assert listed['pending_stock_receivable_shares'] == 0
    assert listed['ledger'][0]['event'] == 'shares_listed_t1_locked'
    book.close_session(DAYS[4], {'600000.SH': 1})
    assert book.expected_closed_ledger() == listed['ledger']


def test_paper_book_refuses_skipped_sessions_and_rehashed_claim_forgery():
    book = _book()
    with pytest.raises(ContractError, match='governed calendar'):
        book.open_session(DAYS[1])
    book.open_session(DAYS[0])
    with pytest.raises(ContractError, match='governed calendar'):
        book.open_session(DAYS[0])
    snapshot = book.close_session(DAYS[0], {'600000.SH': 10})['snapshot']
    wrong_panel = copy.deepcopy(snapshot)
    with pytest.raises(ContractError, match='panel binding'):
        _book(snapshot={**wrong_panel, 'event_panel_generation_id': 'd' * 64})
    book = _book(snapshot=snapshot)
    book.open_session(DAYS[1])
    ex_snapshot = book.close_session(DAYS[1], {})['snapshot']
    forged = copy.deepcopy(ex_snapshot)
    forged['cash_receivables'][EVENT_ID] = 50.0
    forged['checksum_sha256'] = sha256_json({k: v for k, v in forged.items()
                                             if k != 'checksum_sha256'})
    with pytest.raises(ContractError, match='claims do not reconcile'):
        _book(snapshot=forged)


def test_fractional_stock_entitlement_fails_without_mutating_closed_book():
    book = _book()
    book.open_session(DAYS[0])
    closed = book.close_session(DAYS[0], {'600000.SH': 3})['snapshot']
    with pytest.raises(ContractError, match='not whole shares'):
        book.open_session(DAYS[1])
    assert book.snapshot() == closed
    with pytest.raises(ContractError, match='fractional stock entitlement'):
        _book(snapshot={**closed, 'last_closed_session': DAYS[1],
                        'checksum_sha256': sha256_json({
                            **{k: v for k, v in closed.items() if k != 'checksum_sha256'},
                            'last_closed_session': DAYS[1],
                        })})


def test_paper_open_portfolio_settles_cash_and_lists_t1_locked_zero_cost_shares():
    book = _book()
    initial = [{
        'instrument': '600000.SH', 'quantity': 10, 'average_cost': 8.0,
        'buy_locked_quantity': 0, 'sellable_quantity': 10,
    }]
    first = book.open_portfolio_session(DAYS[0], initial, 100.0)
    assert first['available_cash_cny'] == 100.0
    book.close_session(DAYS[0], {'600000.SH': 10})

    ex = book.open_portfolio_session(DAYS[1], initial, 100.0)
    assert ex['available_cash_cny'] == 100.0
    assert ex['effects']['pending_cash_receivable_cny'] == 5.0
    assert ex['effects']['pending_stock_receivable_shares'] == 1
    # A sale after the record date does not cancel the receivable.
    book.close_session(DAYS[1], {})
    book.open_portfolio_session(DAYS[2], [], 100.0)
    book.close_session(DAYS[2], {})
    paid = book.open_portfolio_session(DAYS[3], [], 100.0)
    assert paid['available_cash_cny'] == 105.0
    assert paid['effects']['pending_cash_receivable_cny'] == 0.0
    book.close_session(DAYS[3], {})
    listed = book.open_portfolio_session(DAYS[4], [], 105.0)
    assert listed['holdings'] == [{
        'instrument': '600000.SH', 'quantity': 1, 'average_cost': 0.0,
        'buy_locked_quantity': 1, 'sellable_quantity': 0,
    }]


def test_paper_open_portfolio_unlocks_prior_buy_and_dilutes_cost_on_listing():
    book = _book()
    held = [{
        'instrument': '600000.SH', 'quantity': 10, 'average_cost': 8.0,
        'buy_locked_quantity': 2, 'sellable_quantity': 8,
    }]
    first = book.open_portfolio_session(DAYS[0], held, 100.0)
    assert first['holdings'][0]['buy_locked_quantity'] == 2
    book.close_session(DAYS[0], {'600000.SH': 10})
    for day in DAYS[1:4]:
        opened = book.open_portfolio_session(day, held, 100.0)
        assert opened['holdings'][0]['sellable_quantity'] == 10
        book.close_session(day, {'600000.SH': 10})
    listed = book.open_portfolio_session(DAYS[4], held, 105.0)
    holding = listed['holdings'][0]
    assert holding['quantity'] == 11
    assert holding['average_cost'] == pytest.approx(80.0 / 11)
    assert holding['buy_locked_quantity'] == 1
    assert holding['sellable_quantity'] == 10
    assert held[0]['quantity'] == 10


def test_invalid_opening_inventory_does_not_advance_paper_action_book():
    book = _book()
    book.open_session(DAYS[0])
    closed = book.close_session(DAYS[0], {'600000.SH': 10})['snapshot']
    invalid = [{
        'instrument': '600000.SH', 'quantity': 10, 'average_cost': 8.0,
        'buy_locked_quantity': 2, 'sellable_quantity': 10,
    }]
    with pytest.raises(ContractError, match='holdings do not reconcile'):
        book.open_portfolio_session(DAYS[1], invalid, 100.0)
    assert book.snapshot() == closed
    good = [{**invalid[0], 'sellable_quantity': 8}]
    assert book.open_portfolio_session(DAYS[1], good, 100.0)[
        'effects']['pending_stock_receivable_shares'] == 1
