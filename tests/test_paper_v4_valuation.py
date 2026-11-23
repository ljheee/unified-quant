from __future__ import annotations

import pytest
import numpy as np

from tests.test_paper_corporate_action_book import DAYS, _book
from uq.errors import ContractError
from uq.execution.v4_valuation import value_paper_v4_close


NAME = '600000.SH'
HOLDINGS = {NAME: {'quantity': 10}}


def _ex_book():
    book = _book()
    book.open_session(DAYS[0])
    book.close_session(DAYS[0], {NAME: 10})
    book.open_session(DAYS[1])
    return book


def test_suspended_ex_date_uses_reference_for_holding_and_stock_claim() -> None:
    book = _ex_book()
    value = value_paper_v4_close(
        day=DAYS[1], holdings=HOLDINGS, book=book, market={},
        facts={NAME: {'suspended': np.bool_(True), 'limit_reference_price': 6.67}},
        previous_prices={NAME: 10.0},
    )
    assert value.price_rows() == [{'instrument': NAME, 'price': 6.67}]
    assert value.holdings_value_cny == pytest.approx(66.7)
    assert value.stock_receivable_value_cny == pytest.approx(6.67)

    book.close_session(DAYS[1], {NAME: 10})
    book.open_session(DAYS[2])
    later = value_paper_v4_close(
        day=DAYS[2], holdings=HOLDINGS, book=book, market={},
        facts={NAME: {'suspended': True, 'limit_reference_price': 6.5}},
        previous_prices=value.prices,
    )
    assert later.prices[NAME] == 6.67
    assert later.stock_receivable_value_cny == pytest.approx(6.67)


def test_published_close_wins_and_missing_fact_or_prior_price_refuses() -> None:
    book = _ex_book()
    raw = value_paper_v4_close(
        day=DAYS[1], holdings=HOLDINGS, book=book,
        market={NAME: {'close': 7.0}}, facts={}, previous_prices={NAME: 10.0},
    )
    assert raw.prices[NAME] == 7.0
    with pytest.raises(ContractError, match='missing usable close'):
        value_paper_v4_close(
            day=DAYS[1], holdings=HOLDINGS, book=book, market={},
            facts={NAME: {'suspended': False, 'limit_reference_price': 6.67}},
            previous_prices={NAME: 10.0},
        )
    book.close_session(DAYS[1], {NAME: 10})
    book.open_session(DAYS[2])
    with pytest.raises(ContractError, match='no prior close'):
        value_paper_v4_close(
            day=DAYS[2], holdings=HOLDINGS, book=book, market={},
            facts={NAME: {'suspended': True, 'limit_reference_price': 6.5}},
            previous_prices={},
        )
