from __future__ import annotations

import copy
import json
from pathlib import Path
from uuid import uuid5, NAMESPACE_URL

import pytest

from uq.contracts.model_layer import (
    ModelContractLoader,
    create_reviewed_quality_decision,
    paper_execution_identities,
)
from uq.contracts.gate_contracts import sha256_json
from uq.errors import ContractError
from uq.research_chain.contracts import _QUALITY_BINDING_TYPES

ROOT = Path(__file__).parents[1]
FIXTURES = ROOT / "config/schemas/fixtures/paper-execution"
GOLDEN = ROOT / "evidence/paper-execution/phase-0/identity-golden-vectors.json"
FAMILIES = ("execution_config", "order_plan", "execution_result", "paper_portfolio_state")
PAPER_BINDING_TYPES = {
    "execution_config_v1",
    "order_plan_v1",
    "execution_result_v1",
    "paper_portfolio_state_v1",
}


def _valid(family: str) -> dict:
    return json.loads((FIXTURES / f"{family}-valid.json").read_text())


def _reidentify_paper(payload: dict, family: str) -> dict:
    payload["generation_id"] = "0" * 64
    payload["manifest_digest_sha256"] = "0" * 64
    payload["generation_id"], payload["manifest_digest_sha256"] = (
        paper_execution_identities(payload, schema_name=family)
    )
    return payload


def _v2_paper(family: str) -> dict:
    payload = copy.deepcopy(_valid(family))
    payload["contract_version"] = 2
    payload["corporate_action_binding"] = {
        "dataset_type": "corporate_action_events",
        "dataset_generation_id": "b" * 64,
        "data_checksum_sha256": "c" * 64,
    }
    payload["action_calendar_binding"] = {
        "dataset_type": "calendar",
        "dataset_generation_id": "d" * 64,
        "data_checksum_sha256": "e" * 64,
    }
    payload["execution_facts_binding"] = {
        "generation_id": "1" * 64,
        "manifest_digest_sha256": "2" * 64,
        "data_checksum_sha256": "3" * 64,
        "logical_checksum_sha256": "4" * 64,
    }
    if family == "execution_config":
        payload["market_data_binding"]["dataset_family"] = "bars_daily_v2"
        payload["market_data_binding"]["schema_version"] = "v2"
    else:
        payload["market_data_binding"]["family"] = "bars_daily_v2"
    payload["execution_market_binding"] = copy.deepcopy(payload["market_data_binding"])
    payload["execution_market_binding"]["generation_id"] = "5" * 64
    payload["execution_market_binding"]["manifest_digest_sha256"] = "6" * 64
    if family == "execution_config":
        payload["execution_market_binding"]["dataset_family"] = "bars_daily_v2"
        payload["execution_market_binding"]["schema_version"] = "v2"
    else:
        payload["execution_market_binding"]["family"] = "bars_daily_v2"
    payload["corporate_action_model"] = {
        "entitlement_rule": "record_date_end_of_session_shares",
        "ex_date_receivables": "included_in_nav_not_available_for_orders",
        "cash_settlement": "spendable_on_pay_date_session",
        "stock_settlement": "included_in_nav_on_ex_date_and_sellable_from_session_after_div_listdate",
        "fractional_stock_entitlement": "reject",
        "rights_issue": "reviewed_complete_window_exclusion_list_required",
    }
    if family == "paper_portfolio_state":
        payload["previous_state_binding"]["family"] = "paper_portfolio_state_v2"
        payload["execution_result_binding"]["family"] = "execution_result_v2"
        snapshot = {
            "record_version": 1,
            "kind": "paper_v4_action_book",
            "event_panel_generation_id": "b" * 64,
            "event_panel_checksum_sha256": "c" * 64,
            "last_closed_session": payload["state_date"],
            "record_shares": {"a" * 64: 10},
            "cash_receivables": {"a" * 64: 5.0},
            "stock_receivables": {"a" * 64: 1},
        }
        snapshot["checksum_sha256"] = sha256_json(snapshot)
        payload.update({
            "action_book_snapshot": snapshot,
            "corporate_action_ledger": [],
            "cash_receivable_cny": 5.0,
            "stock_receivable_shares": 1,
            "stock_receivable_value_cny": 7.0,
            "valuation_prices": [{"instrument": "600000.SH", "price": 7.0}],
            "holdings_value_cny": 1000.0,
            "portfolio_value_cny": payload["cash"] + 1012.0,
        })
    return _reidentify_paper(payload, family)


@pytest.mark.parametrize("family", FAMILIES)
def test_representative_paper_contract_loads(family: str) -> None:
    payload = _valid(family)
    expected = paper_execution_identities(payload, schema_name=family)
    assert (payload["generation_id"], payload["manifest_digest_sha256"]) == expected
    assert ModelContractLoader.validate(family, payload) is None


def test_v2_paper_config_binds_reviewed_v4_actions_without_widening_v1(tmp_path: Path) -> None:
    from uq.execution.stores import ExecutionConfigStore

    legacy = _valid("execution_config")
    v2 = _v2_paper("execution_config")
    assert ModelContractLoader.validate("execution_config", v2) is None
    assert ModelContractLoader.validate("execution_config", legacy) is None
    with pytest.raises(ContractError):
        ModelContractLoader.validate("execution_config", _reidentify_paper({
            **v2, "contract_version": 1,
        }, "execution_config"))
    with pytest.raises(ContractError):
        ModelContractLoader.validate("execution_config", _reidentify_paper({
            **v2, "corporate_action_binding": legacy["corporate_action_binding"],
        }, "execution_config"))
    with pytest.raises(ContractError):
        ModelContractLoader.validate("execution_config", _reidentify_paper({
            **v2, "action_calendar_binding": {
                **v2["action_calendar_binding"], "dataset_type": "bars",
            },
        }, "execution_config"))
    wrong_timing = copy.deepcopy(v2)
    wrong_timing["corporate_action_model"]["stock_settlement"] = "sellable_on_listing_day"
    with pytest.raises(ContractError):
        ModelContractLoader.validate("execution_config", _reidentify_paper(wrong_timing, "execution_config"))
    with pytest.raises(ContractError, match="requires its reviewed v2 publisher"):
        ExecutionConfigStore(tmp_path).publish(
            v2, quality_decision={}, risk_decision={}, config_publication=None,
        )
    assert not (tmp_path / "execution-configs").exists()


@pytest.mark.parametrize("family", ("order_plan", "execution_result", "paper_portfolio_state"))
def test_v2_paper_following_contracts_load_and_old_versions_stay_readable(family: str) -> None:
    payload = _v2_paper(family)
    assert ModelContractLoader.validate(family, payload) is None
    assert ModelContractLoader.validate(family, _valid(family)) is None
    legacy_binding = copy.deepcopy(payload)
    legacy_binding["corporate_action_binding"] = _valid("execution_config")["corporate_action_binding"]
    with pytest.raises(ContractError):
        ModelContractLoader.validate(family, _reidentify_paper(legacy_binding, family))


def test_v2_paper_state_rejects_rehashed_claim_and_nav_forgery() -> None:
    state = _v2_paper("paper_portfolio_state")
    missing_prices = copy.deepcopy(state)
    del missing_prices["valuation_prices"]
    with pytest.raises(ContractError, match="valuation_prices"):
        ModelContractLoader.validate(
            "paper_portfolio_state", _reidentify_paper(missing_prices, "paper_portfolio_state")
        )
    wrong_family = copy.deepcopy(state)
    wrong_family["previous_state_binding"]["family"] = "paper_portfolio_state_v1"
    with pytest.raises(ContractError, match="paper_portfolio_state_v2"):
        ModelContractLoader.validate("paper_portfolio_state", _reidentify_paper(wrong_family, "paper_portfolio_state"))
    wrong_claims = copy.deepcopy(state)
    wrong_claims["action_book_snapshot"]["cash_receivables"]["a" * 64] = 50.0
    wrong_claims["action_book_snapshot"]["checksum_sha256"] = sha256_json({
        key: value for key, value in wrong_claims["action_book_snapshot"].items()
        if key != "checksum_sha256"
    })
    with pytest.raises(ContractError, match="cash receivables do not reconcile"):
        ModelContractLoader.validate("paper_portfolio_state", _reidentify_paper(wrong_claims, "paper_portfolio_state"))
    wrong_panel = copy.deepcopy(state)
    wrong_panel["action_book_snapshot"]["event_panel_generation_id"] = "d" * 64
    wrong_panel["action_book_snapshot"]["checksum_sha256"] = sha256_json({
        key: value for key, value in wrong_panel["action_book_snapshot"].items()
        if key != "checksum_sha256"
    })
    with pytest.raises(ContractError, match="does not bind its panel"):
        ModelContractLoader.validate("paper_portfolio_state", _reidentify_paper(wrong_panel, "paper_portfolio_state"))
    missing_stock_value = copy.deepcopy(state)
    missing_stock_value["stock_receivable_value_cny"] = 0.0
    missing_stock_value["portfolio_value_cny"] -= 7.0
    with pytest.raises(ContractError, match="stock receivable value"):
        ModelContractLoader.validate("paper_portfolio_state", _reidentify_paper(missing_stock_value, "paper_portfolio_state"))
    wrong_ledger = copy.deepcopy(state)
    wrong_ledger["corporate_action_ledger"] = [{
        "date": "2026-01-05", "event_id": "a" * 64,
        "instrument": "600000.SH", "event": "cash_paid",
        "eligible_record_shares": 10, "cash_receivable_cny": 5.0,
        "stock_receivable_shares": 0, "available_cash_delta_cny": 5.0,
    }]
    with pytest.raises(ContractError, match="ledger does not match"):
        ModelContractLoader.validate("paper_portfolio_state", _reidentify_paper(wrong_ledger, "paper_portfolio_state"))
    wrong_nav = copy.deepcopy(state)
    wrong_nav["portfolio_value_cny"] += 1.0
    with pytest.raises(ContractError, match="NAV does not reconcile"):
        ModelContractLoader.validate("paper_portfolio_state", _reidentify_paper(wrong_nav, "paper_portfolio_state"))


@pytest.mark.parametrize("family", ("execution_config", "order_plan", "execution_result"))
def test_v2_paper_continuation_requires_v2_state_binding(family: str) -> None:
    payload = _v2_paper(family)
    payload["state_mode"] = "continuation"
    payload["input_state_binding"] = {
        "family": "paper_portfolio_state_v2",
        "generation_id": "d" * 64,
        "manifest_digest_sha256": "e" * 64,
        "as_of_date": "2026-01-05",
    }
    if family == "execution_config":
        payload["initial_state"] = None
    else:
        payload["initial_state_provenance_sha256"] = None
    assert ModelContractLoader.validate(family, _reidentify_paper(payload, family)) is None
    payload["input_state_binding"]["family"] = "paper_portfolio_state_v1"
    with pytest.raises(ContractError, match="paper_portfolio_state_v2"):
        ModelContractLoader.validate(family, _reidentify_paper(payload, family))


@pytest.mark.parametrize("family", FAMILIES)
def test_v1_paper_stores_refuse_v2_manifests_before_publication(tmp_path: Path, family: str) -> None:
    from uq.execution.stores import (
        ExecutionConfigStore, ExecutionResultStore, OrderPlanStore, PaperPortfolioStateStore,
    )

    store = {
        "execution_config": ExecutionConfigStore,
        "order_plan": OrderPlanStore,
        "execution_result": ExecutionResultStore,
        "paper_portfolio_state": PaperPortfolioStateStore,
    }[family](tmp_path)
    manifest = _v2_paper(family)
    with pytest.raises(ContractError, match="requires its reviewed v2 publisher"):
        if family == "execution_config":
            store.publish(manifest, quality_decision={}, risk_decision={}, config_publication=None)
        elif family == "order_plan":
            store.publish(manifest, None, quality_decision={}, risk_decision={})
        else:
            store.publish(manifest, None, quality_decision={})
    assert not store.directory.exists()
    partition = store._partition_path(manifest)
    partition.mkdir(parents=True)
    (partition / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ContractError, match="requires its reviewed v2 reader"):
        store.read(manifest["generation_id"])


@pytest.mark.parametrize(
    "path",
    sorted((FIXTURES).glob("*-negative-*.json")),
)
def test_paper_contract_negative_fixtures_fail_closed(path: Path) -> None:
    family = path.name.split("-negative-", 1)[0]
    payload = json.loads(path.read_text())
    with pytest.raises(ContractError):
        ModelContractLoader.validate(family, payload)


def test_every_paper_family_has_two_distinct_negative_fixtures() -> None:
    for family in FAMILIES:
        paths = sorted(FIXTURES.glob(f"{family}-negative-*.json"))
        assert len(paths) >= 2
        assert {json.loads(path.read_text()) != _valid(family) for path in paths} == {True}


def test_identity_golden_vectors_are_persisted_stable_and_sensitive() -> None:
    golden = json.loads(GOLDEN.read_text())
    for family in FAMILIES:
        payload = _valid(family)
        generation, digest = paper_execution_identities(payload, schema_name=family)
        assert golden["vectors"][family]["generation_id"] == generation
        assert golden["vectors"][family]["manifest_digest_sha256"] == digest
        metadata = copy.deepcopy(payload)
        metadata.update(
            run_id=str(uuid5(NAMESPACE_URL, "paper-execution-metadata")),
            created_at="2026-09-09T01:00:00+00:00",
            quality_report_checksum_sha256="f" * 64,
            generation_id="0" * 64,
            manifest_digest_sha256="0" * 64,
        )
        stable_generation, review_changed_digest = paper_execution_identities(
            metadata, schema_name=family
        )
        assert stable_generation == generation
        assert review_changed_digest != digest
        semantic = copy.deepcopy(payload)
        if family == "execution_config":
            semantic["lot_size"] += 100
        elif family == "order_plan":
            semantic["row_count"] += 1
        elif family == "execution_result":
            semantic["opening_cash"] += 1.0
        else:
            semantic["cash"] += 1.0
        semantic.update(generation_id="0" * 64, manifest_digest_sha256="0" * 64)
        assert paper_execution_identities(semantic, schema_name=family)[0] != generation


def test_paper_families_are_registered_for_quality_and_providers() -> None:
    from uq.contracts.model_layer import _MODEL_QUALITY_REVIEW_REGISTRY

    assert PAPER_BINDING_TYPES <= set(_MODEL_QUALITY_REVIEW_REGISTRY.bindings)
    assert PAPER_BINDING_TYPES <= _QUALITY_BINDING_TYPES
    for binding_type in PAPER_BINDING_TYPES:
        assert _MODEL_QUALITY_REVIEW_REGISTRY.bindings[binding_type]["policy"] == "reject_all"


def test_paper_config_can_bind_reviewed_quality_decision() -> None:
    from tests.review_key import REVIEWER_PRIVATE_KEY

    from uq.contracts.model_layer import bind_reviewed_quality_decision, verify_reviewed_quality_report_signature

    payload = _valid("execution_config")
    checks = [
        {
            "name": "schema_valid", "threshold": True, "observed": True,
            "level": "error", "result": "passed",
        },
        {
            "name": "state_mode_valid", "threshold": True, "observed": True,
            "level": "error", "result": "passed",
        },
        {
            "name": "market_data_binding_resolved", "threshold": True,
            "observed": True, "level": "error", "result": "passed",
        },
        {
            "name": "execution_policy_within_bounds", "threshold": True,
            "observed": True, "level": "error", "result": "passed",
        },
    ]
    # cr.md U9: mint through the reviewer factory so the signature commits to
    # the subject; hand-assembled decisions fail closed at bind time.
    from uq.contracts.model_layer import create_reviewed_quality_decision
    decision = create_reviewed_quality_decision(
        binding_type="execution_config_v1",
        policy="reject_all",
        status="passed",
        checks=checks,
        errors=[],
        warnings=[],
        producer_code_fingerprint="a" * 64,
        private_key_pem=REVIEWER_PRIVATE_KEY,
        subject_generation_id=payload["generation_id"],
    )
    report, checksum = bind_reviewed_quality_decision(
        decision,
        binding_type="execution_config_v1",
        subject_generation_id=payload["generation_id"],
        subject_content_sha256=payload["generation_id"],
    )
    verify_reviewed_quality_report_signature(report)
    assert checksum != payload["quality_report_checksum_sha256"]
    published = copy.deepcopy(payload)
    published["quality_report_checksum_sha256"] = checksum
    published.update(generation_id="0" * 64, manifest_digest_sha256="0" * 64)
    stable_generation, final_digest = paper_execution_identities(
        published, schema_name="execution_config"
    )
    assert stable_generation == payload["generation_id"]
    assert final_digest != payload["manifest_digest_sha256"]
