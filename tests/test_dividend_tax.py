"""Domestic personal dividend tax uses issuer income and FIFO sale dates."""
from __future__ import annotations

import copy

import pytest

from uq.backtest.dividend_tax import DomesticIndividualDividendTaxBook
from uq.errors import ContractError


EVENT = "a" * 64


def test_bonus_share_face_value_is_taxed_when_record_date_lot_is_sold():
    book = DomesticIndividualDividendTaxBook()
    book.apply_daily_net_change(day="2023-07-12", instrument="688466.XSHG", shares=100)
    book.record_entitlement(
        day="2023-07-14", ex_date="2023-07-17", event_id=EVENT,
        instrument="688466.XSHG", eligible_shares=100,
        gross_cash_per_share=0, bonus_shares=20, bonus_face_value_cny=1,
    )
    with pytest.raises(ContractError, match="one whole-share net change"):
        book.apply_daily_net_change(day="2023-07-14", instrument="688466.XSHG", shares=100)
    book.activate(day="2023-07-17", event_id=EVENT)
    book.deliver_bonus(day="2023-07-17", event_id=EVENT)
    assert book.shares("688466.XSHG") == 120
    sale = book.apply_daily_net_change(day="2023-07-18", instrument="688466.XSHG", shares=-100)
    assert sale["taxable_income_cny"] == 20
    assert sale["tax_cny"] == 4
    assert sale["fifo_lots"] == [{
        "acquired_on": "2023-07-12", "sold_shares": 100,
        "taxable_income_cny": 20, "tax_rate": .2,
    }]
    # The issued shares are a later FIFO lot and do not earn this dividend twice.
    assert book.apply_daily_net_change(
        day="2023-07-19", instrument="688466.XSHG", shares=-20,
    )["tax_cny"] == 0


def test_calendar_month_year_edges_and_partial_fifo_sales():
    book = DomesticIndividualDividendTaxBook()
    book.apply_daily_net_change(day="2023-01-28", instrument="600000.XSHG", shares=100)
    book.apply_daily_net_change(day="2023-01-31", instrument="600000.XSHG", shares=100)
    book.record_entitlement(
        day="2023-02-01", ex_date="2023-02-02", event_id=EVENT,
        instrument="600000.XSHG", eligible_shares=200,
        gross_cash_per_share=.2, bonus_shares=0,
    )
    book.activate(day="2023-02-02", event_id=EVENT)
    first = book.apply_daily_net_change(day="2023-02-28", instrument="600000.XSHG", shares=-150)
    assert first["tax_cny"] == 6  # both Jan 28 and Jan 31 lots are one month old
    assert [row["sold_shares"] for row in first["fifo_lots"]] == [100, 50]
    second = book.apply_daily_net_change(day="2023-03-01", instrument="600000.XSHG", shares=-50)
    assert second["tax_cny"] == 1
    assert second["fifo_lots"][0]["tax_rate"] == .1

    year = DomesticIndividualDividendTaxBook()
    year.apply_daily_net_change(day="2023-07-14", instrument="600000.XSHG", shares=100)
    year.record_entitlement(
        day="2023-07-17", ex_date="2023-07-18", event_id=EVENT,
        instrument="600000.XSHG", eligible_shares=100,
        gross_cash_per_share=1, bonus_shares=0,
    )
    year.activate(day="2023-07-18", event_id=EVENT)
    assert year.apply_daily_net_change(
        day="2024-07-14", instrument="600000.XSHG", shares=-50,
    )["tax_cny"] == 5
    assert year.apply_daily_net_change(
        day="2024-07-15", instrument="600000.XSHG", shares=-50,
    )["tax_cny"] == 0


def test_pending_claim_and_invalid_inputs_fail_before_lot_mutation():
    book = DomesticIndividualDividendTaxBook()
    book.apply_daily_net_change(day="2023-07-12", instrument="688466.XSHG", shares=100)
    with pytest.raises(ContractError, match="record shares"):
        book.record_entitlement(
            day="2023-07-14", ex_date="2023-07-17", event_id=EVENT,
            instrument="688466.XSHG", eligible_shares=99,
            gross_cash_per_share=0, bonus_shares=20, bonus_face_value_cny=1,
        )
    book.record_entitlement(
        day="2023-07-14", ex_date="2023-07-17", event_id=EVENT,
        instrument="688466.XSHG", eligible_shares=100,
        gross_cash_per_share=0, bonus_shares=20, bonus_face_value_cny=1,
    )
    with pytest.raises(ContractError, match="precedes an entitled ex date"):
        book.apply_daily_net_change(day="2023-07-15", instrument="688466.XSHG", shares=-50)
    assert book.shares("688466.XSHG") == 100
    with pytest.raises(ContractError, match="duplicate"):
        book.record_entitlement(
            day="2023-07-16", ex_date="2023-07-17", event_id=EVENT,
            instrument="688466.XSHG", eligible_shares=100,
            gross_cash_per_share=0, bonus_shares=20, bonus_face_value_cny=1,
        )
    book.activate(day="2023-07-17", event_id=EVENT)
    book.deliver_bonus(day="2023-07-17", event_id=EVENT)
    with pytest.raises(ContractError, match=r"T\+1"):
        book.apply_daily_net_change(day="2023-07-17", instrument="688466.XSHG", shares=-120)
    assert book.shares("688466.XSHG") == 120
    with pytest.raises(ContractError, match="exceeds"):
        book.apply_daily_net_change(day="2023-07-18", instrument="688466.XSHG", shares=-121)
    assert book.shares("688466.XSHG") == 120


def test_single_cash_tax_component_rounds_and_rejects_non_numeric_income():
    book = DomesticIndividualDividendTaxBook()
    book.apply_daily_net_change(day="2023-07-12", instrument="600000.XSHG", shares=3)
    with pytest.raises(ContractError, match="numeric"):
        book.record_entitlement(
            day="2023-07-14", ex_date="2023-07-17", event_id=EVENT,
            instrument="600000.XSHG", eligible_shares=3,
            gross_cash_per_share=True, bonus_shares=0,
        )
    book.record_entitlement(
        day="2023-07-14", ex_date="2023-07-17", event_id=EVENT,
        instrument="600000.XSHG", eligible_shares=3,
        gross_cash_per_share=.03, bonus_shares=0,
    )
    book.activate(day="2023-07-17", event_id=EVENT)
    assert book.apply_daily_net_change(
        day="2023-07-18", instrument="600000.XSHG", shares=-3,
    )["tax_cny"] == .02


def test_cash_and_bonus_tax_round_separately_and_v1_snapshot_keeps_old_semantics():
    book = DomesticIndividualDividendTaxBook()
    book.apply_daily_net_change(day="2023-07-12", instrument="688466.XSHG", shares=40)
    book.record_entitlement(
        day="2023-07-14", ex_date="2023-07-17", event_id=EVENT,
        instrument="688466.XSHG", eligible_shares=40,
        gross_cash_per_share=.025, bonus_shares=1, bonus_face_value_cny=1,
    )
    modern = DomesticIndividualDividendTaxBook.from_snapshot(book.snapshot())
    assert modern.snapshot()["state_version"] == 3
    modern.activate(day="2023-07-17", event_id=EVENT)
    modern.deliver_bonus(day="2023-07-17", event_id=EVENT)
    modern_sale = modern.apply_daily_net_change(
        day="2023-07-18", instrument="688466.XSHG", shares=-1,
    )
    assert modern_sale["taxable_income_cny"] == .05
    assert modern_sale["tax_cny"] == .02  # 0.005 cash + 0.005 bonus, each rounded

    legacy_snapshot = book.snapshot()
    legacy_snapshot["state_version"] = 1
    del legacy_snapshot["events"][0]["capitalization_shares"]
    lot = legacy_snapshot["lots"][0]
    lot["income_per_share"] = {EVENT: "0.05"}
    del lot["cash_income_per_share"]
    del lot["bonus_income_per_share"]
    legacy = DomesticIndividualDividendTaxBook.from_snapshot(legacy_snapshot)
    legacy.activate(day="2023-07-17", event_id=EVENT)
    legacy.deliver_bonus(day="2023-07-17", event_id=EVENT)
    assert legacy.apply_daily_net_change(
        day="2023-07-18", instrument="688466.XSHG", shares=-1,
    )["tax_cny"] == .01
    assert legacy.snapshot()["state_version"] == 3

    version_two = book.snapshot()
    version_two["state_version"] = 2
    del version_two["events"][0]["capitalization_shares"]
    assert DomesticIndividualDividendTaxBook.from_snapshot(version_two).snapshot()[
        "events"
    ][0]["capitalization_shares"] == 0


def test_capitalization_delivery_adds_nontaxable_fifo_lot_and_survives_restart():
    book = DomesticIndividualDividendTaxBook()
    book.apply_daily_net_change(day="2023-07-12", instrument="688466.XSHG", shares=100)
    book.record_entitlement(
        day="2023-07-14", ex_date="2023-07-17", event_id=EVENT,
        instrument="688466.XSHG", eligible_shares=100,
        gross_cash_per_share=0, bonus_shares=20,
        capitalization_shares=40, bonus_face_value_cny=1,
    )
    restored = DomesticIndividualDividendTaxBook.from_snapshot(book.snapshot())
    assert restored.snapshot()["events"][0]["capitalization_shares"] == 40
    restored.activate(day="2023-07-17", event_id=EVENT)
    restored.deliver_stock(day="2023-07-17", event_id=EVENT)
    assert restored.shares("688466.XSHG") == 160
    with pytest.raises(ContractError, match=r"T\+1"):
        restored.apply_daily_net_change(
            day="2023-07-17", instrument="688466.XSHG", shares=-160,
        )
    restored = DomesticIndividualDividendTaxBook.from_snapshot(restored.snapshot())
    assert restored.apply_daily_net_change(
        day="2023-07-18", instrument="688466.XSHG", shares=-100,
    )["tax_cny"] == 4
    assert restored.apply_daily_net_change(
        day="2023-07-19", instrument="688466.XSHG", shares=-60,
    )["tax_cny"] == 0


def test_capitalization_only_claim_can_be_delivered_and_bad_snapshot_rejected():
    book = DomesticIndividualDividendTaxBook()
    book.apply_daily_net_change(day="2023-07-12", instrument="600000.XSHG", shares=100)
    book.record_entitlement(
        day="2023-07-14", ex_date="2023-07-17", event_id=EVENT,
        instrument="600000.XSHG", eligible_shares=100,
        gross_cash_per_share=0, bonus_shares=0, capitalization_shares=40,
    )
    book.activate(day="2023-07-17", event_id=EVENT)
    book.deliver_stock(day="2023-07-17", event_id=EVENT)
    assert book.shares("600000.XSHG") == 140
    assert book.apply_daily_net_change(
        day="2023-07-18", instrument="600000.XSHG", shares=-100,
    )["tax_cny"] == 0

    bad = copy.deepcopy(book.snapshot())
    bad["events"][0]["capitalization_shares"] = -1
    with pytest.raises(ContractError, match="event snapshot"):
        DomesticIndividualDividendTaxBook.from_snapshot(bad)


def test_intraday_offset_has_zero_net_change_and_cannot_be_settled_twice():
    book = DomesticIndividualDividendTaxBook()
    book.apply_daily_net_change(day="2023-07-12", instrument="600000.XSHG", shares=100)
    book.record_entitlement(
        day="2023-07-14", ex_date="2023-07-17", event_id=EVENT,
        instrument="600000.XSHG", eligible_shares=100,
        gross_cash_per_share=1, bonus_shares=0,
    )
    book.activate(day="2023-07-17", event_id=EVENT)
    # Selling 100 and buying 100 within the session is a zero end-of-day
    # change under the account-level tax rule.
    assert book.apply_daily_net_change(
        day="2023-07-18", instrument="600000.XSHG", shares=0,
    ) is None
    assert book.shares("600000.XSHG") == 100
    with pytest.raises(ContractError, match="one whole-share net change"):
        book.apply_daily_net_change(day="2023-07-18", instrument="600000.XSHG", shares=-100)
    assert book.apply_daily_net_change(
        day="2023-07-19", instrument="600000.XSHG", shares=-100,
    )["tax_cny"] == 20


def test_snapshot_restart_preserves_pending_income_fifo_and_settlement_guard():
    book = DomesticIndividualDividendTaxBook()
    book.apply_daily_net_change(day="2023-07-12", instrument="688466.XSHG", shares=100)
    book.record_entitlement(
        day="2023-07-14", ex_date="2023-07-17", event_id=EVENT,
        instrument="688466.XSHG", eligible_shares=100,
        gross_cash_per_share=.4, bonus_shares=20, bonus_face_value_cny=1,
    )
    restored = DomesticIndividualDividendTaxBook.from_snapshot(book.snapshot())
    assert restored.snapshot() == book.snapshot()
    restored.activate(day="2023-07-17", event_id=EVENT)
    restored.deliver_bonus(day="2023-07-17", event_id=EVENT)
    restored = DomesticIndividualDividendTaxBook.from_snapshot(restored.snapshot())
    assert restored.apply_daily_net_change(
        day="2023-07-18", instrument="688466.XSHG", shares=-50,
    )["tax_cny"] == 6
    restored = DomesticIndividualDividendTaxBook.from_snapshot(restored.snapshot())
    with pytest.raises(ContractError, match="one whole-share net change"):
        restored.apply_daily_net_change(day="2023-07-18", instrument="688466.XSHG", shares=-50)
    assert restored.shares("688466.XSHG") == 70
    assert restored.apply_daily_net_change(
        day="2023-07-19", instrument="688466.XSHG", shares=-50,
    )["tax_cny"] == 6
    assert len(restored.snapshot()["settled"]) == 1

    bad = copy.deepcopy(book.snapshot())
    bad["lots"][0]["income_per_share"][EVENT] = "NaN"
    with pytest.raises(ContractError, match="lot income"):
        DomesticIndividualDividendTaxBook.from_snapshot(bad)
