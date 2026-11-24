"""Issuer tax inputs bind every event, document byte and market-panel generation."""

from __future__ import annotations

import hashlib
import json
from datetime import date

import pandas as pd
import pytest

from uq.backtest.corporate_actions import (
    ACTION_EVENT_COLUMNS, dividend_coverage_row, dividend_resolution_coverage_row,
    pure_share_cash_coverage_row, rights_issue_coverage_row, special_action_coverage_row,
)
from uq.backtest.dividend_tax_review import load_domestic_individual_tax_review
from uq.errors import ContractError
from uq.research_chain.owning_contracts import BacktestMarketDatasetStore


START, END = "2023-07-14", "2023-07-18"
EVENT_ID = "a" * 64


def _fixture(tmp_path, *, after_tax=0.0):
    panel = pd.DataFrame([
        rights_issue_coverage_row(start_date=START, end_date=END, source_approval_ref="test-rights"),
        dividend_coverage_row(start_date=START, end_date=END, source_approval_ref="test-dividends"),
        special_action_coverage_row(start_date=START, end_date=END, source_approval_ref="test-special"),
        dividend_resolution_coverage_row(start_date=START, end_date=END,
                                         source_approval_ref="test-dividends", review_digest="b" * 64),
        pure_share_cash_coverage_row(start_date=START, end_date=END,
                                     source_approval_ref="test-dividends", review_digest="c" * 64),
        {"event_type": "dividend", "event_id": EVENT_ID, "instrument": "688466.XSHG",
         "record_date": START, "ex_date": "2023-07-17", "pay_date": None,
         "div_listdate": "2023-07-17", "cash_div_after_tax": after_tax,
         "stock_div_per_share": .2, "source_announcement_date": "2023-07-11",
         "implementation_announcement_date": "2023-07-11",
         "source_record_id": EVENT_ID, "source_approval_ref": "test-dividends",
         "reason": "implemented_dividend", "window_start": None,
         "window_end": None, "coverage_complete": None},
    ], columns=ACTION_EVENT_COLUMNS)
    market_root = tmp_path / "market"
    manifest = BacktestMarketDatasetStore(market_root).publish(
        panel, dataset_type="corporate_action_events", window_start=date.fromisoformat(START),
        window_end=date.fromisoformat(END), sources={"primary": "synthetic"},
        producer="test", dataset_version="5.0.0",
    )
    review_root = tmp_path / "review"
    review_root.mkdir()
    issuer_bytes = b"synthetic issuer tax notice: bonus face CNY 1"
    (review_root / "notice.txt").write_bytes(issuer_bytes)
    document = {
        "review_version": 1, "account_class": "domestic_individual_ordinary_a_share",
        "window_start": START, "window_end": END,
        "event_panel_generation_id": manifest["generation_id"],
        "event_panel_checksum_sha256": manifest["data_checksum_sha256"],
        "source_approval_ref": "test-review-only",
        "decisions": [{
            "event_id": EVENT_ID, "instrument": "688466.XSHG",
            "record_date": START, "ex_date": "2023-07-17",
            "gross_cash_per_share": after_tax,
            "bonus_shares_per_share": .2, "bonus_face_value_cny": 1,
            "issuer_notice_date": "2023-07-11",
            "source_document_path": "notice.txt",
            "source_document_sha256": hashlib.sha256(issuer_bytes).hexdigest(),
        }],
    }
    review_path = review_root / "tax-review.json"
    _write(review_path, document)
    return market_root, review_path, document


def _write(path, document):
    path.write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8")


def test_complete_review_binds_bonus_income_and_panel(tmp_path):
    market_root, review_path, document = _fixture(tmp_path)
    reviewed = load_domestic_individual_tax_review(market_root, review_path)
    assert reviewed["event_panel_generation_id"] == document["event_panel_generation_id"]
    assert reviewed["events"][EVENT_ID]["bonus_face_value_cny"] == 1
    assert reviewed["review_sha256"] == hashlib.sha256(review_path.read_bytes()).hexdigest()


def test_review_rejects_missing_or_wrong_event(tmp_path):
    market_root, review_path, document = _fixture(tmp_path)
    document["decisions"] = []
    _write(review_path, document)
    with pytest.raises(ContractError, match="cover every dividend"):
        load_domestic_individual_tax_review(market_root, review_path)
    document["decisions"][0:0] = [{
        "event_id": EVENT_ID, "instrument": "688466.XSHG",
        "record_date": START, "ex_date": "2023-07-18",
        "gross_cash_per_share": 0, "bonus_shares_per_share": .2,
        "bonus_face_value_cny": 1, "issuer_notice_date": "2023-07-11",
        "source_document_path": "notice.txt",
        "source_document_sha256": hashlib.sha256((review_path.parent / "notice.txt").read_bytes()).hexdigest(),
    }]
    _write(review_path, document)
    with pytest.raises(ContractError, match="identity or dates"):
        load_domestic_individual_tax_review(market_root, review_path)


@pytest.mark.parametrize("field,value", [
    ("bonus_face_value_cny", 0), ("bonus_shares_per_share", .3),
    ("issuer_notice_date", "2023-07-17"),
])
def test_review_rejects_unfunded_or_late_bonus(tmp_path, field, value):
    market_root, review_path, document = _fixture(tmp_path)
    document["decisions"][0][field] = value
    _write(review_path, document)
    with pytest.raises(ContractError, match="bonus face value|too late"):
        load_domestic_individual_tax_review(market_root, review_path)


def test_review_rejects_gross_below_panel_cash(tmp_path):
    market_root, review_path, document = _fixture(tmp_path, after_tax=.1)
    document["decisions"][0]["gross_cash_per_share"] = .05
    _write(review_path, document)
    with pytest.raises(ContractError, match="income differs"):
        load_domestic_individual_tax_review(market_root, review_path)


def test_review_rejects_changed_document_and_symlink(tmp_path):
    market_root, review_path, document = _fixture(tmp_path)
    notice = review_path.parent / "notice.txt"
    notice.write_bytes(b"changed")
    with pytest.raises(ContractError, match="checksum mismatch"):
        load_domestic_individual_tax_review(market_root, review_path)
    notice.unlink()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    notice.symlink_to(outside)
    with pytest.raises(ContractError, match="symbolic links"):
        load_domestic_individual_tax_review(market_root, review_path)


def test_review_rejects_changed_panel_bytes(tmp_path):
    market_root, review_path, document = _fixture(tmp_path)
    data_path = (market_root / "backtest_market_data"
                 / f"dataset={document['event_panel_generation_id']}" / "data.parquet")
    data_path.write_bytes(data_path.read_bytes() + b"tampered")
    with pytest.raises(ContractError, match="tampered corporate_action_events dataset checksum"):
        load_domestic_individual_tax_review(market_root, review_path)


def test_review_rejects_duplicate_json_key(tmp_path):
    market_root, review_path, document = _fixture(tmp_path)
    payload = json.dumps(document)
    review_path.write_text(payload.replace('"review_version": 1',
                                         '"review_version": 1, "review_version": 1'), encoding="utf-8")
    with pytest.raises(ContractError, match="malformed"):
        load_domestic_individual_tax_review(market_root, review_path)
