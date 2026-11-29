from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
from datetime import date
from pathlib import Path
from typing import Any, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .canonical_v2 import file_sha256_bytes
from .paths import reject_symlinks_within
from .gate_contracts import (
    adjustment_snapshot_generation,
    canonical_json,
    factor_manifest_identities,
    sha256_bytes,
    validate_contract,
    validate_contract_path,
    validate_contract_with_linear_unique_items,
)
from ..errors import ContractError
from ..runtime import require_production_review_key

_SCHEMA_NAMES = {
    "accepted_factor_index_query",
    "accepted_factor_index_response",
    "label_set",
    "model_dataset",
    "model_definition",
    "model_run",
    "model_artifact",
    "qlib_dataset_export",
    "qlib_init_receipt",
    "prediction_set",
    "feature_schema",
    "feature_schema_v2",
    "feature_preprocessing",
    "feature_preprocessing_v2",
    "factor_exposure_panel",
    "sample_construction",
    "portfolio_definition",
    "target_weights",
    "benchmark_weight_panel",
    "backtest_config",
    "backtest_config_v2",
    "backtest_config_v3",
    "backtest_config_v4",
    "backtest_config_v5",
    "backtest_result_v2",
    "backtest_result_v3",
    "backtest_result_v4",
    "backtest_result_v5",
    "backtest_result",
    "execution_config",
    "order_plan",
    "execution_result",
    "paper_portfolio_state",
}
_PAPER_EXECUTION_FAMILIES = {
    "execution_config", "order_plan", "execution_result", "paper_portfolio_state",
}
_RUN_LOCAL_FIELDS = {"run_id", "created_at"}
_QUALITY_BOUND_FIELDS = {
    "model_dataset": {"quality_report_checksum_sha256", "logical_fingerprint", "input_feature_schema_manifest_digest_sha256"},
    "feature_preprocessing": {"quality_report_checksum_sha256", "input_feature_schema_manifest_digest_sha256"},
    "feature_preprocessing_v2": {"quality_report_checksum_sha256", "input_feature_schema_manifest_digest_sha256"},
    "factor_exposure_panel": {"quality_report_checksum_sha256"},
    "sample_construction": {"quality_report_checksum_sha256"},
    "model_definition": {"quality_report_checksum_sha256", "model_run_content_generation_id"},
    "model_run": {"quality_report_checksum_sha256"},
    "qlib_dataset_export": {"export_layout", "quality_report_checksum_sha256", "provider_uri_sha256"},
    "qlib_init_receipt": {"quality_report_checksum_sha256", "resolved_provider_uri_sha256", "cache_root"},
    "prediction_set": {"quality_report_checksum_sha256"},
}
_MODEL_CONTRACT_FAMILIES = {
    *_SCHEMA_NAMES, "model_quality_report", "paper_execution_template_v2",
    "paper_execution_template_v3", "paper_execution_template_v4",
    "paper_execution_template_v5",
}
_RESEARCH_SCHEMA_NAMES = {
    "research_run_request",
    "research_run_request_v2",
    "research_run_request_v3",
    "research_run_request_v4",
    "research_run_request_v5",
    "research_run_request_v6",
    "research_run_request_v7",
    "research_run_request_v8",
    "research_run_request_v9",
    "research_run_request_v10", "research_run_request_v11",
    "research_run_request_v12",

    "research_run_state",
    "research_run_result",
    "model_definition_template",
    "portfolio_definition_template",
    "dataset_policy_template",
    "quality_decision",
}
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ED25519_SIGNATURE_HEX = re.compile(r"^[0-9a-f]{128}$")
_ORDERING_FIELDS = ("factor_set", "factor_version", "partition_date", "generation_id")
_RESEARCH_IDENTITY_EXCLUDED_FIELDS = {
    "research_run_request": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v2": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v3": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v4": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v5": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v6": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v7": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v8": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v9": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v10": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v11": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_request_v12": {"request_content_generation_id", "manifest_digest_sha256", *_RUN_LOCAL_FIELDS},
    "research_run_state": {"state_content_generation_id", "manifest_digest_sha256"},
    "research_run_result": {
        "result_content_generation_id", "manifest_digest_sha256",
        "request_manifest_digest_sha256", *_RUN_LOCAL_FIELDS,
    },
    "model_definition_template": {"template_generation_id", "template_manifest_digest_sha256"},
    "dataset_policy_template": {"template_generation_id", "template_manifest_digest_sha256"},
    "portfolio_definition_template": {"template_generation_id", "template_manifest_digest_sha256"},
    "quality_decision": {"decision_checksum_sha256"},
}
_RESEARCH_FAILURE_REASONS = {
    "request_invalid", "input_unresolved", "input_tampered", "lineage_mismatch",
    "quality_decision_missing", "quality_decision_rejected", "stage_failed",
    "store_read_failed", "overwrite_conflict", "reproducibility_failed",
    "result_reconciliation_failed",
}
_RESEARCH_STATUS_REASONS = {
    "passed": None,
    "warning": None,
    "blocked": _RESEARCH_FAILURE_REASONS,
    "failed": _RESEARCH_FAILURE_REASONS,
}
_FACTOR_TRUST_ANCHOR_IDS = {"factor-review-key-v1"}
# Single source for the research stage orders — schema validation (below),
# research_chain.resolver (stage plans) and research_chain.contracts
# (physical layout) all derive from these two lists. V3 inserts
# paper_execution; its runtime is disabled (runner._validate_plan), so every
# executable request numbers stages by V1.
RESEARCH_STAGE_ORDER_V1 = [
    "resolve_request", "factor_computation", "dataset_preparation", "qlib_export",
    "model_training", "prediction_publication", "portfolio_construction",
    "backtest_execution", "result_reconciliation",
]
RESEARCH_STAGE_ORDER_V3 = [
    *RESEARCH_STAGE_ORDER_V1[:-1], "paper_execution", *RESEARCH_STAGE_ORDER_V1[-1:],
]
_RESEARCH_STAGE_ORDER_V1 = RESEARCH_STAGE_ORDER_V1
_RESEARCH_STAGE_ORDER_V3 = RESEARCH_STAGE_ORDER_V3


def _reject_non_finite(value: Any) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ContractError("non-finite number is forbidden")
    if isinstance(value, dict):
        for item in value.values():
            _reject_non_finite(item)
    elif isinstance(value, list):
        for item in value:
            _reject_non_finite(item)


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def model_manifest_identities(
    payload: Mapping[str, Any],
    *,
    schema_name: str,
    exclude_fields: set[str] | None = None,
    digest_exclude_fields: set[str] | None = None,
) -> tuple[str, str]:
    """Return stable content generation and manifest digest."""
    if schema_name not in _SCHEMA_NAMES:
        raise ContractError(f"unknown model contract family: {schema_name}")
    document = dict(payload)
    for key in ("generation_id", "manifest_digest_sha256"):
        value = document.get(key)
        if not isinstance(value, str) or not _SHA256.fullmatch(value):
            raise ContractError(f"{schema_name} missing valid {key}")
        del document[key]
    excluded_fields = _RUN_LOCAL_FIELDS | (exclude_fields or set())
    generation_payload = {key: value for key, value in document.items() if key not in excluded_fields}
    generation_id = sha256_json(generation_payload)
    digest_document = {**document, "generation_id": generation_id}
    digest_document = {
        key: value for key, value in digest_document.items()
        if key not in (digest_exclude_fields or set())
    }
    manifest_digest = sha256_json(digest_document)
    return generation_id, manifest_digest


def paper_execution_identities(
    payload: Mapping[str, Any],
    *,
    schema_name: str,
) -> tuple[str, str]:
    """Return stable semantic generation and durable paper manifest digest."""
    if schema_name not in _PAPER_EXECUTION_FAMILIES:
        raise ContractError(f"unknown paper execution contract family: {schema_name}")
    document = dict(payload)
    for key in ("generation_id", "manifest_digest_sha256"):
        value = document.get(key)
        if not isinstance(value, str) or not _SHA256.fullmatch(value):
            raise ContractError(f"{schema_name} missing valid {key}")
        del document[key]
    generation_excluded = {
        *_RUN_LOCAL_FIELDS,
        "quality_report_checksum_sha256",
    }
    if schema_name == "execution_config":
        generation_excluded.add("risk_decision_binding")
    generation_document = {
        key: value for key, value in document.items()
        if key not in generation_excluded
    }
    generation_id = sha256_json(generation_document)
    digest_document = {**document, "generation_id": generation_id}
    manifest_digest = sha256_json(digest_document)
    return generation_id, manifest_digest


def initial_state_provenance_sha256(initial_state: Mapping[str, Any]) -> str:
    """Canonical content commitment for an execution config initial state.

    cr.md U13: the provenance hash must commit to the declared holdings, cash
    and valuation basis; a self-asserted opaque 64-hex string no longer
    passes validation.
    """
    return sha256_json({
        "family": "paper_initial_state_v1",
        "cash": initial_state["cash"],
        "holdings": initial_state["holdings"],
        "valuation_price_basis": initial_state["valuation_price_basis"],
    })


def _validate_paper_execution_bindings(payload: dict[str, Any], *, schema_name: str) -> None:
    version = payload.get("contract_version")
    state_family = f"paper_portfolio_state_v{version}"
    result_family = f"execution_result_v{version}"
    required_families = {
        "target_weights_binding": "target_weights_v1",
        "risk_decision_binding": "risk_decision_v1",
    }
    if schema_name != "execution_config":
        required_families["calendar_binding"] = "trading_calendar_v1"
        required_families["suspension_binding"] = "suspension_snapshot_v1"
        if version == 1:
            required_families["corporate_action_binding"] = "corporate_action_v1"
    for field, expected_family in required_families.items():
        binding = payload.get(field)
        if isinstance(binding, dict) and binding.get("family") != expected_family:
            raise ContractError(f"paper {field} must bind {expected_family}")
    state_binding = payload.get("input_state_binding")
    if isinstance(state_binding, dict) and state_binding.get("family") != state_family:
        raise ContractError(f"paper input state must bind {state_family}")
    previous = payload.get("previous_state_binding")
    if isinstance(previous, dict) and previous.get("family") != state_family:
        raise ContractError(f"paper previous state must bind {state_family}")
    result = payload.get("execution_result_binding")
    if isinstance(result, dict) and result.get("family") != result_family:
        raise ContractError(f"paper execution result must bind {result_family}")
    if version in {3, 4}:
        review = payload["dividend_tax_review_binding"]
        panel = payload["corporate_action_binding"]
        if (review["event_panel_generation_id"] != panel["dataset_generation_id"]
                or review["event_panel_checksum_sha256"] != panel["data_checksum_sha256"]
                or review["account_class"] != payload["dividend_tax_account_model"]["account_class"]):
            raise ContractError("paper v3 tax review differs from action panel or account class")
    if schema_name == "execution_config" and payload.get("state_mode") == "initial":
        # cr.md U13: recompute the provenance from the declared initial state
        # content so the hash is a commitment, not an existence-only claim.
        initial_state = payload["initial_state"]
        if initial_state["provenance_sha256"] != initial_state_provenance_sha256(initial_state):
            raise ContractError(
                "execution_config initial state provenance does not commit to the initial state content"
            )


def _validate_paper_state_accounting(payload: dict[str, Any]) -> None:
    version = payload["contract_version"]
    snapshot = payload["action_book_snapshot"]
    panel = payload["corporate_action_binding"]
    if (snapshot["event_panel_generation_id"] != panel["dataset_generation_id"]
            or snapshot["event_panel_checksum_sha256"] != panel["data_checksum_sha256"]
            or snapshot["last_closed_session"] != payload["state_date"]):
        raise ContractError(f"paper v{version} state action book does not bind its panel and state date")
    snapshot_payload = {key: value for key, value in snapshot.items() if key != "checksum_sha256"}
    if snapshot["checksum_sha256"] != sha256_json(snapshot_payload):
        raise ContractError(f"paper v{version} state action book checksum mismatch")
    for event in payload["corporate_action_ledger"]:
        if (event["date"] != payload["state_date"]
                or snapshot["record_shares"].get(event["event_id"])
                != event["eligible_record_shares"]):
            raise ContractError(f"paper v{version} state action ledger does not match closed entitlements")
    if not math.isclose(
        sum(snapshot["cash_receivables"].values()), payload["cash_receivable_cny"],
        rel_tol=0.0, abs_tol=1e-6,
    ):
        raise ContractError(f"paper v{version} state cash receivables do not reconcile")
    if sum(snapshot["stock_receivables"].values()) != payload["stock_receivable_shares"]:
        raise ContractError(f"paper v{version} state stock receivables do not reconcile")
    stock_shares = payload["stock_receivable_shares"]
    stock_value = payload["stock_receivable_value_cny"]
    if (stock_shares == 0 and stock_value != 0) or (stock_shares > 0 and stock_value <= 0):
        raise ContractError(f"paper v{version} state stock receivable value is inconsistent with shares")
    if payload["row_count"] == 0 and payload["holdings_value_cny"] != 0:
        raise ContractError(f"paper v{version} state empty holdings have nonzero market value")
    tax_payable = 0.0
    if payload["contract_version"] in {3, 4}:
        from ..backtest.dividend_tax import DomesticIndividualDividendTaxBook

        tax = payload["dividend_tax_book_snapshot"]
        review = payload["dividend_tax_review_binding"]
        if (snapshot["dividend_tax_review_binding"] != review
                or tax["dividend_tax_review_binding"] != review
                or tax["event_panel_generation_id"] != panel["dataset_generation_id"]
                or tax["event_panel_checksum_sha256"] != panel["data_checksum_sha256"]
                or tax["last_closed_session"] != payload["state_date"]):
            raise ContractError("paper v3 tax state does not bind review, panel and date")
        tax_payload = {key: value for key, value in tax.items() if key != "checksum_sha256"}
        if tax["checksum_sha256"] != sha256_json(tax_payload):
            raise ContractError("paper v3 tax state checksum mismatch")
        tax_book = DomesticIndividualDividendTaxBook.from_snapshot(
            tax["dividend_tax_book_state"]
        )
        tax_state = tax_book.snapshot()
        if (tax_state["state_version"] != 3
                or tax_state["last_day"] is not None
                and tax_state["last_day"] > payload["state_date"]):
            raise ContractError("paper v3 tax lots are newer than state or use an old version")
        tax_payable = payload["dividend_tax_payable_cny"]
        if (tax_payable > payload["total_dividend_tax_cny"] + 1e-8
                or not math.isclose(tax_payable, tax["payable_cny"], rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(payload["total_dividend_tax_cny"], tax["total_tax_cny"],
                                    rel_tol=0.0, abs_tol=1e-6)
                or not math.isclose(payload["spendable_cash_cny"], payload["cash"] - tax_payable,
                                    rel_tol=0.0, abs_tol=1e-6)
                or payload["spendable_cash_cny"] < 0):
            raise ContractError("paper v3 tax cash and payable do not reconcile")
        for row in payload["dividend_tax_ledger"]:
            if row["date"] != payload["state_date"]:
                raise ContractError("paper v3 tax ledger date differs from state")
            if row["event"] == "prior_session_tax_debit":
                if (row["instrument"] != "" or row["tax_cny"] != 0
                        or row["cash_delta_cny"] >= 0
                        or row["payable_after_cny"] != 0):
                    raise ContractError("paper v3 tax debit ledger is invalid")
            elif (row["instrument"] == "" or row["tax_cny"] <= 0
                  or row["cash_delta_cny"] != 0):
                raise ContractError("paper v3 tax accrual ledger is invalid")
    accounted_value = (
        payload["cash"] + payload["cash_receivable_cny"]
        + payload["stock_receivable_value_cny"] + payload["holdings_value_cny"]
        - tax_payable
    )
    if not math.isclose(accounted_value, payload["portfolio_value_cny"],
                        rel_tol=0.0, abs_tol=1e-6):
        raise ContractError(f"paper v{version} state NAV does not reconcile")


def _validate_paper_execution_state_transition(payload: dict[str, Any]) -> None:
    if payload["state_mode"] == "continuation":
        previous = payload["previous_state_binding"]
        result = payload["execution_result_binding"]
        if not isinstance(previous, dict) or not isinstance(result, dict):
            raise ContractError("continuation paper state requires prior state and result bindings")
        if previous["generation_id"] == payload["generation_id"]:
            raise ContractError("paper state may not bind itself as previous state")
        if result["generation_id"] == payload["generation_id"]:
            raise ContractError("paper state may not bind itself as execution result")
    elif payload["previous_state_binding"] is not None:
        raise ContractError("initial paper state must not bind a previous state")


def _validate_paper_execution_transition_mode(payload: dict[str, Any]) -> None:
    if payload["state_mode"] == "continuation":
        if not isinstance(payload.get("input_state_binding"), dict):
            raise ContractError("continuation paper transition requires input state binding")
        if payload.get("initial_state_provenance_sha256") is not None:
            raise ContractError("continuation paper transition must not carry initial state")
        return
    # cr.md H13: an initial transition must always carry lineage for the first
    # state; carrying an input state binding used to waive the provenance check.
    if payload.get("initial_state_provenance_sha256") is None:
        raise ContractError("initial paper transition requires initial state provenance")
    if isinstance(payload.get("input_state_binding"), dict):
        raise ContractError("initial paper transition must not bind an input state")


def validate_quality_decision_owning_report(report: Mapping[str, Any]) -> str:
    """Validate factor or signed model owning reports without re-signing them."""
    if report.get("binding_type") == "factor_v1":
        validate_contract("quality_report.v1.json", dict(report))
        factor_checksum = sha256_bytes(canonical_json(dict(report)))
        failed_error_checks = [
            check for check in report.get("checks", [])
            if check.get("result") == "failed" and check.get("level", "error") == "error"
        ]
        if report.get("status") == "passed" and failed_error_checks:
            raise ContractError("passed factor quality report contains failed checks")
        if not _FACTOR_TRUST_ANCHOR_IDS:
            raise ContractError("factor quality trust anchor registry is unavailable")
        return factor_checksum
    _reject_non_finite(report)
    validate_model_contract("model_quality_report", dict(report))
    checksum_payload = {key: value for key, value in report.items() if key != "report_checksum_sha256"}
    checksum = sha256_json(checksum_payload)
    if report.get("report_checksum_sha256") != checksum:
        raise ContractError("model quality report canonical checksum mismatch")
    _MODEL_QUALITY_REVIEW_REGISTRY.validate_report(dict(report))
    verify_reviewed_quality_report_signature(report)
    return checksum


def _validate_qlib_export_file_paths(payload: Mapping[str, Any]) -> None:
    """The `files[].path` uniqueness rule, enforced in linear time.

    The published schema states `uniqueItems: true`, but the generic jsonschema
    implementation compares every pair and takes hours on a real export. The
    contract's actual invariant is stronger and cheaper to check: no two entries
    may name the same file, even if their checksums differ.
    """
    seen: set[str] = set()
    for entry in payload["files"]:
        path = entry["path"]
        if path in seen:
            raise ContractError(f"duplicate Qlib export file path: {path}")
        seen.add(path)


def validate_model_contract(schema_name: str, payload: dict[str, Any]) -> None:
    if schema_name == "model_definition" and payload.get("contract_version") == 2:
        validate_contract("model_definition.v2.json", payload)
        return
    if schema_name == "portfolio_definition" and payload.get("contract_version") == 2:
        validate_contract("portfolio_definition.v2.json", payload)
        return
    if schema_name == "portfolio_definition" and payload.get("contract_version") == 3:
        validate_contract("portfolio_definition.v3.json", payload)
        return
    if schema_name == "model_dataset":
        validate_contract("model_dataset.v1.json", payload)
        return
    if schema_name == "sample_construction":
        validate_contract("sample_construction.v1.json", payload)
        return
    if schema_name == "qlib_dataset_export":
        schema_name = (
            "qlib_dataset_export.v2.json"
            if payload.get("contract_version") == 2
            else "qlib_dataset_export.v1.json"
        )
        validate_contract_with_linear_unique_items(schema_name, payload)
        _validate_qlib_export_file_paths(payload)
        return
    if schema_name == "qlib_init_receipt" and payload.get("contract_version") == 2:
        validate_contract(f"{schema_name}.v2.json", payload)
        return
    if schema_name == "model_quality_report":
        validate_contract("model_quality_report.v2.json", payload)
    elif schema_name in {"paper_execution_template_v2", "paper_execution_template_v3",
                         "paper_execution_template_v4", "paper_execution_template_v5"}:
        validate_contract(f"{schema_name}.json", payload)
    elif schema_name == "backtest_config_v2":
        validate_contract("backtest_config.v2.json", payload)
    elif schema_name == "backtest_result_v2":
        validate_contract("backtest_result.v2.json", payload)
    elif schema_name in {"backtest_config_v3", "backtest_result_v3"}:
        validate_contract(schema_name.replace("_v3", ".v3.json"), payload)
    elif schema_name in {"backtest_config_v4", "backtest_result_v4",
                         "backtest_config_v5", "backtest_result_v5"}:
        validate_contract(schema_name.replace("_v4", ".v4.json").replace("_v5", ".v5.json"), payload)
    elif schema_name == "feature_schema_v2":
        validate_contract("feature_schema.v2.json", payload)
    elif schema_name == "benchmark_weight_panel":
        validate_contract(
            "benchmark_weight_panel.v3.json"
            if payload.get("contract_version") == 3
            else "benchmark_weight_panel.v2.json"
            if payload.get("contract_version") == 2
            else "benchmark_weight_panel.v1.json",
            payload,
        )
    elif schema_name == "feature_preprocessing_v2":
        validate_contract("feature_preprocessing.v2.json", payload)
    elif schema_name in _PAPER_EXECUTION_FAMILIES and payload.get("contract_version") in {2, 3, 4}:
        validate_contract(f"{schema_name}.v{payload['contract_version']}.json", payload)
    elif schema_name in _SCHEMA_NAMES:
        validate_contract(f"{schema_name}.v1.json", payload)
    else:
        raise ContractError(f"unknown model contract family: {schema_name}")


def research_stage_plan_sha256() -> str:
    """Return the normative Research Chain stage-plan digest."""
    return sha256_json({
        "schema_version": "v1",
        "stage_plan": [
            "resolve_request",
            "factor_computation",
            "dataset_preparation",
            "qlib_export",
            "model_training",
            "prediction_publication",
            "portfolio_construction",
            "backtest_execution",
            "result_reconciliation",
        ],
    })


def research_stage_plan_v2_sha256() -> str:
    """Return the externally reviewed Research Chain stage-plan v2 digest."""
    return sha256_json({
        "schema_version": "v2",
        "stage_plan": [
            "resolve_request",
            "factor_computation",
            "dataset_preparation",
            "qlib_export",
            "model_training",
            "prediction_publication",
            "portfolio_construction",
            "backtest_execution",
            "result_reconciliation",
        ],
    })


def research_stage_plan_v3_sha256() -> str:
    """Return the externally reviewed Research Chain stage-plan v3 digest."""
    return sha256_json({
        "schema_version": "v3",
        "stage_plan": [
            "resolve_request",
            "factor_computation",
            "dataset_preparation",
            "qlib_export",
            "model_training",
            "prediction_publication",
            "portfolio_construction",
            "backtest_execution",
            "paper_execution",
            "result_reconciliation",
        ],
    })


def research_stage_plan_v4_sha256() -> str:
    """Return the externally reviewed Research Chain stage-plan v4 digest."""
    return sha256_json({
        "schema_version": "v4",
        "stage_plan": [
            "resolve_request",
            "factor_computation",
            "dataset_preparation",
            "qlib_export",
            "model_training",
            "prediction_publication",
            "portfolio_construction",
            "backtest_execution",
            "paper_execution",
            "result_reconciliation",
        ],
    })


def research_stage_plan_v5_sha256() -> str:
    """Return the externally reviewed Research Chain stage-plan v5 digest."""
    return sha256_json({
        "schema_version": "v5",
        "stage_plan": [
            "resolve_request",
            "factor_computation",
            "dataset_preparation",
            "qlib_export",
            "model_training",
            "prediction_publication",
            "portfolio_construction",
            "backtest_execution",
            "paper_execution",
            "result_reconciliation",
        ],
    })


def research_stage_plan_v6_sha256() -> str:
    """Return the externally reviewed Research Chain stage-plan v6 digest.

    v6 adds the sample-construction binding to the dataset stage but does not
    change the stage order. Keeping the digest versioned means a v5 request can
    never silently acquire v6 semantics.
    """
    return sha256_json({
        "schema_version": "v6",
        "stage_plan": [
            "resolve_request",
            "factor_computation",
            "dataset_preparation",
            "qlib_export",
            "model_training",
            "prediction_publication",
            "portfolio_construction",
            "backtest_execution",
            "paper_execution",
            "result_reconciliation",
        ],
    })


def _without_physical_path(value: Any) -> Any:
    if isinstance(value, list):
        return [_without_physical_path(item) for item in value]
    if isinstance(value, dict):
        return {key: _without_physical_path(item) for key, item in value.items() if key != "physical_path"}
    return value


def _without_result_self_identity(value: Any) -> Any:
    if isinstance(value, list):
        return [_without_result_self_identity(item) for item in value]
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            if (
                key in {"generation_id", "manifest_digest_sha256"}
                and isinstance(item, dict)
                and item.get("output_family") == "research_run_result"
            ):
                continue
            if (
                key == "quality_decision_checksum_sha256"
                and isinstance(item, str)
                and value.get("output_family") == "research_run_result"
            ):
                continue
            output[key] = _without_result_self_identity(item)
        return output
    return value


def research_contract_identities(
    payload: Mapping[str, Any],
    *,
    schema_name: str,
) -> tuple[str, str]:
    """Derive research-chain content identity and complete manifest digest."""
    document = dict(payload)
    if schema_name == "model_definition_template":
        content_field, digest_field = "template_generation_id", "template_manifest_digest_sha256"
    elif schema_name == "dataset_policy_template":
        content_field, digest_field = "template_generation_id", "template_manifest_digest_sha256"
    elif schema_name == "portfolio_definition_template":
        content_field, digest_field = "template_generation_id", "template_manifest_digest_sha256"
    elif schema_name in {"research_run_request", "research_run_request_v2", "research_run_request_v3", "research_run_request_v4", "research_run_request_v5", "research_run_request_v6", "research_run_request_v7", "research_run_request_v8", "research_run_request_v9", "research_run_request_v10", "research_run_request_v11", "research_run_request_v12"}:
        content_field, digest_field = "request_content_generation_id", "manifest_digest_sha256"
    elif schema_name == "research_run_state":
        content_field, digest_field = "state_content_generation_id", "manifest_digest_sha256"
    elif schema_name == "research_run_result":
        content_field, digest_field = "result_content_generation_id", "manifest_digest_sha256"
    else:
        raise ContractError(f"unknown research contract family: {schema_name}")

    for key in (content_field, digest_field):
        value = document.get(key)
        if not isinstance(value, str) or not _SHA256.fullmatch(value):
            raise ContractError(f"{schema_name} missing valid {key}")
        del document[key]

    excluded_fields = _RESEARCH_IDENTITY_EXCLUDED_FIELDS.get(schema_name, set()).copy()
    excluded_fields.add(content_field)
    excluded_fields.add(digest_field)

    generation_document = document
    if schema_name == "research_run_result":
        generation_document = _without_result_self_identity(_without_physical_path(document))
        for stage_record in generation_document.get("stage_records", []):
            if stage_record.get("stage") == "result_reconciliation":
                stage_record["output_bindings"] = []
                continue
            for binding in stage_record.get("output_bindings", []):
                if binding.get("output_family") == "research_run_result":
                    binding["manifest_digest_sha256"] = ""
                    binding["quality_decision_checksum_sha256"] = ""
    generation = sha256_json({
        key: value for key, value in generation_document.items() if key not in excluded_fields
    })
    digest_document = {key: value for key, value in document.items() if key != digest_field}
    digest_document[content_field] = generation
    if schema_name == "research_run_result":
        digest_document = _without_result_self_identity(_without_physical_path(digest_document))
        for stage_record in digest_document.get("stage_records", []):
            if stage_record.get("stage") == "result_reconciliation":
                stage_record["output_bindings"] = []
    return generation, sha256_json(digest_document)


def _validate_stage_record_order(
    stages: list[dict[str, Any]], *, require_complete: bool, payload: dict[str, Any] | None = None
) -> None:
    # V3 through V11 share the ten-stage order (paper_execution before
    # result_reconciliation); only V1/V2 omit the paper stage.  The state/result
    # enums were widened as executable request versions were added, but this
    # mapping must also retain the paper stage for each one.
    stage_order = (
        _RESEARCH_STAGE_ORDER_V3
        if payload.get("contract_version") in {3, 4, 5, 6, 7, 8, 9, 10, 11, 12}
        else _RESEARCH_STAGE_ORDER_V1
    )
    stages_seen: list[str] = []
    for record in stages:
        stage = record.get("stage")
        if not isinstance(stage, str) or stage not in stage_order:
            raise ContractError("invalid stage in stage records")
        stages_seen.append(stage)
        status = record.get("status")
        failure_reason = record.get("failure_reason")
        if status not in _RESEARCH_STATUS_REASONS:
            raise ContractError("invalid stage status")
        allowed_reasons = _RESEARCH_STATUS_REASONS[status]
        if status in {"blocked", "failed"} and failure_reason not in allowed_reasons:
            raise ContractError("stage failure reason is missing or invalid")
        if status in {"running", "passed", "warning"} and failure_reason is not None:
            raise ContractError("successful stage has a failure reason")
        for binding in record.get("output_bindings", []):
            binding_reason = binding.get("failure_reason")
            if binding_reason is not None and binding_reason not in _RESEARCH_FAILURE_REASONS:
                raise ContractError("stage output binding has invalid failure reason")
            if status in {"passed", "warning"} and binding_reason is not None:
                raise ContractError("successful stage has a failed output binding")
            if status in {"blocked", "failed"} and binding_reason is not None and failure_reason != binding_reason:
                raise ContractError("stage and output failure reasons conflict")
    if len(stages_seen) != len(set(stages_seen)):
        raise ContractError("stage records contain duplicates")
    indexes = [stage_order.index(stage) for stage in stages_seen]
    if indexes != sorted(indexes):
        raise ContractError("stage records are not in normative order")
    if indexes != list(range(len(stages_seen))):
        raise ContractError("stage records contain gaps")
    terminal_statuses = {"failed", "blocked"}
    seen_terminal = False
    for stage, record in zip(stages_seen, stages):
        if record["status"] in terminal_statuses:
            seen_terminal = True
        elif seen_terminal:
            raise ContractError("stage records contain later progress after terminal status")
    if not require_complete and stages:
        latest_status = stages[-1]["status"]
        final_status = payload.get("final_status") if payload else None
        if final_status != latest_status:
            raise ContractError("state final status does not match latest stage status")
    if require_complete:
        if stages_seen != stage_order:
            raise ContractError("result must contain the complete normative stage order")
        if any(item["status"] not in {"passed", "warning"} for item in stages):
            raise ContractError("complete result contains non-successful stage")
        readback = payload.get("readback_status") if payload else None
        if not isinstance(readback, dict) or not readback or any(value != "passed" for value in readback.values()):
            raise ContractError("complete result readback is not passed")
    elif payload is not None and stages:
        if payload.get("final_status") != stages[-1]["status"]:
            raise ContractError("state final status does not match latest stage status")


def _validate_v9_paper_split(request: Mapping[str, Any]) -> None:
    """Keep the v9 paper decision window strictly on the declared OOS split."""
    splits = request["dataset_policy_template"]["split_policy"]["splits"]
    test = [item for item in splits if item["name"] == "test"]
    if len(test) != 1:
        raise ContractError("v9 paper request requires exactly one test split")
    train = [item for item in splits if item["name"] == "train"]
    validation = [item for item in splits if item["name"] == "validation"]
    if len(train) != 1 or len(validation) != 1 or len(splits) != 3:
        raise ContractError("v9 paper request requires one train, validation, and test split")
    try:
        request_start = date.fromisoformat(request["window_start_date"])
        request_end = date.fromisoformat(request["window_end_date"])
        paper = request["paper_execution_template"]
        paper_start = date.fromisoformat(paper["paper_window_start_date"])
        paper_end = date.fromisoformat(paper["paper_window_end_date"])
        bounds = {
            item["name"]: (date.fromisoformat(item["start_date"]),
                           date.fromisoformat(item["end_date"]))
            for item in splits
        }
    except (TypeError, ValueError) as exc:
        raise ContractError("v9 paper request has an invalid split or window date") from exc
    if (any(not request_start <= start <= end <= request_end
            for start, end in bounds.values())
            or not bounds["train"][1] < bounds["validation"][0]
            or not bounds["validation"][1] < bounds["test"][0]
            or not request_start <= paper_start == bounds["test"][0]
            <= bounds["test"][1] < paper_end <= request_end):
        raise ContractError("v9 paper decisions must be the isolated test split with a later execution session")


class ModelContractLoader:
    """Load and verify a durable model-layer contract document."""

    def __init__(self, accepted_root: Path | str | None = None) -> None:
        self.accepted_root = None if accepted_root is None else Path(accepted_root)

    def load(self, schema_name: str, path: Path | str) -> dict[str, Any]:
        artifact_path = Path(path)
        try:
            raw = artifact_path.read_bytes()
        except FileNotFoundError as exc:
            raise ContractError(f"missing {schema_name} contract") from exc
        except OSError as exc:
            raise ContractError(f"unreadable {schema_name} contract") from exc
        root = self.accepted_root
        if root is not None:
            # Scope first, then resolve: an out-of-root path must read as an
            # unapproved root, not as a symlink finding, so the governance answer
            # stays the same whichever way the path is spelled.
            try:
                artifact_path.absolute().relative_to(Path(root).absolute())
            except ValueError as exc:
                raise ContractError("accepted contract lies outside approved root") from exc
        resolved = self._safe_resolve(artifact_path, root=root)
        if root is not None:
            root_resolved = self._safe_resolve(root, root=root)
            try:
                contained = resolved.is_relative_to(root_resolved)
            except ValueError:
                contained = False
            if not contained:
                raise ContractError("accepted contract lies outside approved root")
        try:
            payload = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(
                ContractError(f"non-finite JSON constant: {value}")
            ))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ContractError(f"malformed {schema_name} contract serialization") from exc
        if not isinstance(payload, dict):
            raise ContractError("contract must be a JSON object")
        self.validate(schema_name, payload)
        return payload

    @staticmethod
    def _safe_resolve(path: Path, *, root: Path | None = None) -> Path:
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ContractError(f"unsafe or missing contract path: {path}") from exc
        if root is not None:
            # With a configured accepted root the rule is scoped to that root: the
            # layout above it belongs to the operating system, links inside it do
            # not (external review B9).
            return reject_symlinks_within(root, path, label="accepted contract path")
        # Without a configured root there is no governed scope to scope to, so the
        # loader keeps the strictest reading available and refuses any link in the
        # lexical path.  That includes the operating system's own ``/tmp`` and
        # ``/var`` links, so a caller reading from a store must pass that store's
        # root as ``accepted_root`` -- omitting it turns an ordinary macOS store
        # root into a refusal (external review B9-B).  The strict default is
        # deliberate: an unscoped caller gets a conservative refusal, never a
        # silently widened read.
        if any(item.is_symlink() for item in (path, *path.parents)):
            raise ContractError("symbolic links are forbidden in accepted contracts")
        return resolved

    @staticmethod
    def validate(schema_name: str, payload: dict[str, Any]) -> None:
        if schema_name == "model_quality_report.v1":
            _reject_non_finite(payload)
            validate_contract("model_quality_report.v1.json", payload)
            checksum_payload = {key: value for key, value in payload.items() if key != "report_checksum_sha256"}
            if payload["report_checksum_sha256"] != sha256_json(checksum_payload):
                raise ContractError("model quality report checksum mismatch")
            return
        if schema_name in _RESEARCH_SCHEMA_NAMES:
            _reject_non_finite(payload)
            template_schema = None
            if schema_name == "portfolio_definition_template":
                version = payload.get("contract_version", 1)
                if version in {2, 3}:
                    template_schema = f"portfolio_definition_template.v{version}.json"
            schema_file = template_schema or (
                f"{schema_name}.json"
                if schema_name in {
                    "research_run_request_v2", "research_run_request_v3",
                    "research_run_request_v4", "research_run_request_v5",
                    "research_run_request_v6", "research_run_request_v7",
                    "research_run_request_v8", "research_run_request_v9",
                    "research_run_request_v10", "research_run_request_v11",
                    "research_run_request_v12",
                    "paper_execution_template_v2", "paper_execution_template_v3",
                    "paper_execution_template_v4", "paper_execution_template_v5",
                }
                else f"{schema_name}.v1.json"
            )
            validate_contract(schema_file, payload)
            if schema_name in {
                "research_run_request_v9", "research_run_request_v10",
                "research_run_request_v11", "research_run_request_v12",
            }:
                _validate_v9_paper_split(payload)
            if schema_name == "research_run_result":
                _validate_stage_record_order(payload["stage_records"], require_complete=True, payload=payload)
                expected_final_status = payload["stage_records"][-1]["status"]
                if payload["final_status"] != expected_final_status:
                    raise ContractError("research result final status mismatch")
            if schema_name == "research_run_state":
                _validate_stage_record_order(payload["stage_records"], require_complete=False, payload=payload)
            content_field = {
                "model_definition_template": "template_generation_id",
                "dataset_policy_template": "template_generation_id",
                "portfolio_definition_template": "template_generation_id",
                "research_run_request": "request_content_generation_id",
                "research_run_request_v2": "request_content_generation_id",
                "research_run_request_v3": "request_content_generation_id",
                "research_run_request_v4": "request_content_generation_id",
                "research_run_request_v5": "request_content_generation_id",
                "research_run_request_v6": "request_content_generation_id",
                "research_run_request_v7": "request_content_generation_id",
                "research_run_request_v8": "request_content_generation_id",
                "research_run_request_v9": "request_content_generation_id",
                "research_run_request_v10": "request_content_generation_id",
                "research_run_request_v11": "request_content_generation_id",
                "research_run_request_v12": "request_content_generation_id",
                "research_run_state": "state_content_generation_id",
                "research_run_result": "result_content_generation_id",
                "quality_decision": "decision_checksum_sha256",
            }[schema_name]
            if schema_name == "quality_decision":
                report = payload.get("owning_report")
                if not isinstance(report, dict):
                    raise ContractError("quality decision missing owning report")
                expected_checksum = validate_quality_decision_owning_report(report)
                if payload[content_field] != expected_checksum:
                    raise ContractError("quality decision checksum mismatch")
                if payload.get("binding_type") != report.get("binding_type"):
                    raise ContractError("quality decision binding mismatch")
                if payload.get("subject_generation_id") != report.get("bound_generation_id"):
                    raise ContractError("quality decision subject generation mismatch")
                subject_digest = report.get("subject_content_sha256")
                if payload.get("subject_manifest_digest_sha256") != (None if subject_digest is None else subject_digest):
                    raise ContractError("quality decision subject digest mismatch")
                if report.get("binding_type") == "factor_v1":
                    if payload.get("trust_anchor_id") not in _FACTOR_TRUST_ANCHOR_IDS:
                        raise ContractError("quality decision trust anchor mismatch")
                elif payload.get("trust_anchor_id") != report.get("key_id"):
                    raise ContractError("quality decision trust anchor mismatch")
                return
            expected_generation, expected_digest = research_contract_identities(
                payload, schema_name=schema_name
            )
            if payload[content_field] != expected_generation:
                raise ContractError(f"{schema_name} stable content identity mismatch")
            digest_field = {
                "model_definition_template": "template_manifest_digest_sha256",
                "dataset_policy_template": "template_manifest_digest_sha256",
                "portfolio_definition_template": "template_manifest_digest_sha256",
                "research_run_request": "manifest_digest_sha256",
                "research_run_request_v2": "manifest_digest_sha256",
                "research_run_request_v3": "manifest_digest_sha256",
                "research_run_request_v4": "manifest_digest_sha256",
                "research_run_request_v5": "manifest_digest_sha256",
                "research_run_request_v6": "manifest_digest_sha256",
                "research_run_request_v7": "manifest_digest_sha256",
                "research_run_request_v8": "manifest_digest_sha256",
                "research_run_request_v9": "manifest_digest_sha256",
                "research_run_request_v10": "manifest_digest_sha256",
                "research_run_request_v11": "manifest_digest_sha256",
                "research_run_request_v12": "manifest_digest_sha256",
                "research_run_state": "manifest_digest_sha256",
                "research_run_result": "manifest_digest_sha256",
            }[schema_name]
            if payload[digest_field] != expected_digest:
                # The message must not name a field this family does not carry:
                # templates bind ``template_manifest_digest_sha256``, and reading
                # ``manifest_digest_sha256`` here turned a governance rejection
                # into a bare KeyError that escaped every ``except ContractError``
                # (external review B8).
                raise ContractError(
                    f"{schema_name} manifest digest mismatch expected={expected_digest} "
                    f"actual={payload[digest_field]}"
                )
            return
        if schema_name not in _MODEL_CONTRACT_FAMILIES:
            raise ContractError(f"unknown model contract family: {schema_name}")
        _reject_non_finite(payload)
        validate_model_contract(schema_name, payload)
        if schema_name in {"paper_execution_template_v2", "paper_execution_template_v3",
                           "paper_execution_template_v4", "paper_execution_template_v5"}:
            if schema_name in {"paper_execution_template_v4", "paper_execution_template_v5"}:
                review = payload["dividend_tax_review_binding"]
                panel = payload["corporate_action_binding"]
                if (review["event_panel_generation_id"] != panel["dataset_generation_id"]
                        or review["event_panel_checksum_sha256"] != panel["data_checksum_sha256"]
                        or review["account_class"]
                        != payload["dividend_tax_account_model"]["account_class"]):
                    raise ContractError("paper v4 template tax review differs from action panel")
            return
        if schema_name in _PAPER_EXECUTION_FAMILIES:
            expected_generation, expected_digest = paper_execution_identities(
                payload, schema_name=schema_name
            )
            if payload["generation_id"] != expected_generation:
                raise ContractError(
                    f"{schema_name} stable generation mismatch expected={expected_generation} actual={payload['generation_id']}"
                )
            if payload["manifest_digest_sha256"] != expected_digest:
                raise ContractError(
                    f"{schema_name} manifest digest mismatch expected={expected_digest} actual={payload['manifest_digest_sha256']}"
                )
            _validate_paper_execution_bindings(payload, schema_name=schema_name)
            if schema_name in {"order_plan", "execution_result"}:
                _validate_paper_execution_transition_mode(payload)
            if schema_name == "paper_portfolio_state":
                _validate_paper_execution_state_transition(payload)
                if payload.get("contract_version") in {2, 3, 4}:
                    _validate_paper_state_accounting(payload)
            return
        if schema_name in {"accepted_factor_index_query", "accepted_factor_index_response", "model_quality_report"}:
            if schema_name == "model_quality_report":
                checksum_payload = {key: value for key, value in payload.items() if key != "report_checksum_sha256"}
                if payload["report_checksum_sha256"] != sha256_json(checksum_payload):
                    raise ContractError("model quality report checksum mismatch")
                verify_reviewed_quality_report_signature(payload)
            return
        if schema_name in ("portfolio_definition", "target_weights", "backtest_config", "backtest_config_v2", "backtest_config_v3", "backtest_config_v4", "backtest_config_v5", "backtest_result", "backtest_result_v2", "backtest_result_v3", "backtest_result_v4", "backtest_result_v5"):
            exclude_fields = set()
        else:
            exclude_fields = _QUALITY_BOUND_FIELDS.get(schema_name, {"quality_report_checksum_sha256"}).copy()
        digest_exclude_fields: set[str] = set()
        if schema_name == "qlib_dataset_export":
            digest_exclude_fields = {"export_layout", "quality_report_checksum_sha256", "provider_uri_sha256"}
        elif schema_name == "qlib_init_receipt":
            digest_exclude_fields = {"export_manifest_digest_sha256", "resolved_provider_uri_sha256", "cache_root"}
        if schema_name == "model_dataset":
            exclude_fields.add("logical_fingerprint")
        elif schema_name in {"accepted_factor_index_query", "accepted_factor_index_response", "feature_schema"}:
            exclude_fields = set()
        expected_generation, expected_digest = model_manifest_identities(
            payload, schema_name=schema_name, exclude_fields=exclude_fields,
            digest_exclude_fields=digest_exclude_fields,
        )
        if payload["generation_id"] != expected_generation:
            raise ContractError(
                f"{schema_name} stable generation mismatch expected={expected_generation} actual={payload['generation_id']}"
            )
        if payload["manifest_digest_sha256"] != expected_digest:
            raise ContractError(
                f"{schema_name} manifest digest mismatch expected={expected_digest} actual={payload['manifest_digest_sha256']}"
            )


class ModelQualityReviewTrustAnchor:
    """Typed view over the out-of-band external reviewer public key."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path or Path(__file__).resolve().parents[3] / "config/model-quality-trust-anchor.v1.json")
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ContractError("model quality trust anchor is unavailable or malformed") from exc
        if payload.get("trust_anchor_version") != 1 or payload.get("status") != "active":
            raise ContractError("model quality trust anchor is not active")
        if payload.get("algorithm") != "Ed25519":
            raise ContractError("unsupported model quality trust anchor algorithm")
        public_key_hex = payload.get("public_key_hex")
        if not isinstance(public_key_hex, str) or not re.fullmatch(r"[0-9a-f]{64}", public_key_hex):
            raise ContractError("model quality trust anchor has an invalid public key")
        require_production_review_key(
            public_key_hex, context="model quality trust anchor"
        )
        if payload.get("registry_sha256") != sha256_bytes_file(self.path.parent / "model-quality-reviews.v1.json"):
            raise ContractError("model quality review registry is not anchored")
        self.key_id = payload.get("key_id")
        self.public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))

    def verify(self, payload: Mapping[str, Any], signature_hex: str) -> None:
        if not isinstance(signature_hex, str) or not _ED25519_SIGNATURE_HEX.fullmatch(signature_hex):
            raise ContractError("invalid model quality review signature length")
        try:
            self.public_key.verify(bytes.fromhex(signature_hex), canonical_json(dict(payload)))
        except (ValueError, InvalidSignature) as exc:
            raise ContractError("model quality review signature mismatch") from exc


def sha256_bytes_file(path: Path) -> str:
    return file_sha256_bytes(path.read_bytes())


class ModelQualityReviewRegistry:
    """Typed view over the externally reviewed quality-check registry."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path or Path(__file__).resolve().parents[3] / "config/model-quality-reviews.v1.json")
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ContractError("model quality review registry is unavailable or malformed") from exc
        if payload.get("registry_version") != 1 or payload.get("status") != "reviewed":
            raise ContractError("model quality review registry is not reviewed")
        if not isinstance(payload.get("reviewer"), str) or not payload["reviewer"]:
            raise ContractError("model quality review registry has no reviewer")
        bindings = payload.get("bindings")
        if not isinstance(bindings, dict):
            raise ContractError("model quality review registry has no bindings")
        # 2026-10-10 residual R1: unify the status口径 with the factor and
        # canonical sides (factors/store.py, contracts/canonical_v2.py) —
        # reject_all admits only "passed". A reject_all binding that also
        # admits "warning" contradicts the policy name and previously let a
        # warning decision mint and bind (e.g. model_artifact_v1). Fail
        # closed at load so the contradiction can never be re-registered.
        for binding_type, binding in bindings.items():
            if (
                isinstance(binding, dict)
                and binding.get("policy") == "reject_all"
                and binding.get("allowed_statuses") != ["passed"]
            ):
                raise ContractError(
                    f"reject_all binding {binding_type} must admit only passed status"
                )
        self.reviewer = payload["reviewer"]
        self.bindings = bindings

    def validate_report(self, report: dict[str, Any]) -> None:
        binding_type = report.get("binding_type")
        binding = self.bindings.get(binding_type)
        if not isinstance(binding, dict):
            raise ContractError(f"no reviewed quality policy for {binding_type}")
        if report.get("policy") != binding.get("policy"):
            raise ContractError("quality report policy does not match reviewed registry")
        if report.get("status") not in binding.get("allowed_statuses", []):
            raise ContractError("quality report status is not approved by reviewed registry")
        checks = report.get("checks")
        if not isinstance(checks, list) or not checks:
            raise ContractError("quality report requires reviewed checks")
        allowed = set(binding.get("allowed_checks", []))
        for check in checks:
            if not isinstance(check, dict) or check.get("name") not in allowed:
                raise ContractError(f"quality check is not approved: {check.get('name')}")
            if check.get("result") not in {"passed", "failed"}:
                raise ContractError("quality check result is invalid")
        failed_error_checks = [
            check for check in checks
            if check.get("result") == "failed" and check.get("level", "error") == "error"
        ]
        if report.get("status") == "passed" and failed_error_checks:
            raise ContractError("passed quality report contains failed checks")
        if report.get("status") == "warning" and failed_error_checks:
            raise ContractError("warning quality report contains failed error checks")


_MODEL_QUALITY_REVIEW_REGISTRY = ModelQualityReviewRegistry()
_MODEL_QUALITY_TRUST_ANCHOR = ModelQualityReviewTrustAnchor()


def reviewed_allowed_statuses(binding_type: str) -> list[str]:
    """Return the review statuses the governed registry admits for a family.

    cr.md 8.4 (R1 follow-up): read paths used to carry their own hardcoded
    {"passed", "warning"} set, so they kept admitting warning reports after the
    registry tightened every reject_all binding to passed only. Status
    acceptance has exactly one source: the reviewed registry.
    """
    binding = _MODEL_QUALITY_REVIEW_REGISTRY.bindings.get(binding_type)
    if not isinstance(binding, dict):
        raise ContractError(f"no reviewed quality policy for {binding_type}")
    allowed = binding.get("allowed_statuses")
    if not isinstance(allowed, list) or not allowed:
        raise ContractError(f"reviewed quality policy for {binding_type} declares no statuses")
    return list(allowed)


def verify_reviewed_quality_report_signature(report: Mapping[str, Any]) -> None:
    """Verify that the reviewer-signed decision fields remain unchanged."""
    signed_fields = {
        "report_version", "binding_type", "policy", "status", "checks",
        "errors", "warnings", "key_id", "producer_code_fingerprint", "reviewer",
    }
    if not signed_fields.issubset(report):
        raise ContractError("quality report does not contain a reviewer-signed decision")
    # cr.md U9: the signed payload also covers the subject. The report shape
    # is unchanged (model_quality_report.v2): the signed subject_generation_id
    # is carried by bound_generation_id, which bind_reviewed_quality_decision
    # proves equal to the decision's signed subject before publishing.
    unsigned_payload = {key: report[key] for key in signed_fields}
    unsigned_payload["subject_generation_id"] = report.get("bound_generation_id")
    unsigned_payload["subject_content_sha256"] = report.get("subject_content_sha256")
    _MODEL_QUALITY_TRUST_ANCHOR.verify(
        unsigned_payload,
        signature_hex=report.get("review_signature_sha256"),
    )


def review_signature(
    payload: dict[str, Any],
    *,
    private_key_pem: Path | str,
) -> str:
    """Sign a review payload with the separately held reviewer private key."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    try:
        key = serialization.load_pem_private_key(Path(private_key_pem).read_bytes(), password=None)
    except (OSError, ValueError, TypeError) as exc:
        raise ContractError("reviewer private key is unavailable or malformed") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ContractError("reviewer private key is not Ed25519")
    return key.sign(canonical_json(payload)).hex()


def create_reviewed_quality_decision(
    *,
    binding_type: str,
    policy: str,
    status: str,
    checks: list[dict[str, Any]],
    errors: list[str],
    warnings: list[str],
    producer_code_fingerprint: str,
    private_key_pem: Path | str,
    subject_generation_id: str,
    subject_content_sha256: str | None = None,
) -> dict[str, Any]:
    """Create an immutable decision from the separately held reviewer role."""
    registry_binding = _MODEL_QUALITY_REVIEW_REGISTRY.bindings.get(binding_type)
    if registry_binding is None:
        raise ContractError(f"binding type {binding_type} is not registered in reviewer registry")
    if policy != registry_binding["policy"]:
        raise ContractError(f"policy {policy} does not match registered policy {registry_binding['policy']}")
    if status not in registry_binding["allowed_statuses"]:
        raise ContractError(f"status {status} not in allowed statuses {registry_binding['allowed_statuses']}")
    allowed_check_names = set(registry_binding["allowed_checks"])
    for check in checks:
        if check.get("name") not in allowed_check_names:
            raise ContractError(f"check '{check.get('name')}' not in allowed checks {sorted(allowed_check_names)}")
    # cr.md U9: the reviewer must commit to the reviewed subject inside the
    # signed payload — a subject-less signature was replayable across any
    # subject of the same binding_type (cross-subject replay).
    if not isinstance(subject_generation_id, str) or not _SHA256.fullmatch(subject_generation_id):
        raise ContractError("reviewed quality decision requires a valid subject generation id")
    subject_digest = subject_content_sha256 or subject_generation_id
    if not isinstance(subject_digest, str) or not _SHA256.fullmatch(subject_digest):
        raise ContractError("reviewed quality decision requires a valid subject content checksum")
    unsigned_payload = {
        "binding_type": binding_type, "checks": checks, "errors": errors,
        "key_id": _MODEL_QUALITY_TRUST_ANCHOR.key_id, "policy": policy,
        "producer_code_fingerprint": producer_code_fingerprint,
        "reviewer": _MODEL_QUALITY_REVIEW_REGISTRY.reviewer, "status": status,
        "subject_generation_id": subject_generation_id,
        "subject_content_sha256": subject_digest,
        "warnings": warnings,
    }
    return {
        **unsigned_payload,
        "report_version": 2,
        "review_signature_sha256": review_signature(
            {**unsigned_payload, "report_version": 2}, private_key_pem=private_key_pem
        ),
    }


def bind_reviewed_quality_decision(
    decision: dict[str, Any],
    *,
    binding_type: str,
    subject_generation_id: str,
    subject_content_sha256: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Mechanically bind an unchanged external decision to a stable subject."""
    if isinstance(decision, Mapping) and "owning_report" in decision:
        # cr.md U15: the research-chain resolver hands stages quality_decision.v1
        # envelopes (an already-bound owning report), while reviewers/providers
        # hand the raw signed decision. Adopt the envelope after full
        # verification instead of crashing on the raw-decision field set.
        envelope = dict(decision)
        ModelContractLoader.validate("quality_decision", envelope)
        report = dict(envelope["owning_report"])
        if envelope["binding_type"] != binding_type:
            raise ContractError(f"quality decision does not match {binding_type}")
        if envelope["subject_generation_id"] != subject_generation_id:
            raise ContractError("quality decision is signed for a different subject generation")
        if (
            subject_content_sha256 is not None
            and envelope.get("subject_manifest_digest_sha256") != subject_content_sha256
        ):
            raise ContractError("quality decision is signed for different subject content")
        return report, envelope["decision_checksum_sha256"]
    if not isinstance(decision, dict):
        raise ContractError("external quality decision must be an object")
    # cr.md U9: decisions created before the subject entered the signed field
    # set (11 fields, no subject) fail closed here — the signature must commit
    # to the subject, otherwise it replays across subjects.
    required = {
        "report_version", "binding_type", "policy", "status", "checks",
        "errors", "warnings", "key_id", "producer_code_fingerprint", "reviewer",
        "review_signature_sha256", "subject_generation_id", "subject_content_sha256",
    }
    if set(decision) != required:
        raise ContractError("external quality decision has unexpected or missing fields")
    if decision.get("report_version") != 2 or decision.get("binding_type") != binding_type:
        raise ContractError(f"quality decision does not match {binding_type}")
    subject_digest = subject_content_sha256 or subject_generation_id
    if decision.get("subject_generation_id") != subject_generation_id:
        raise ContractError("quality decision is signed for a different subject generation")
    if decision.get("subject_content_sha256") != subject_digest:
        raise ContractError("quality decision is signed for different subject content")
    _MODEL_QUALITY_REVIEW_REGISTRY.validate_report({**decision, "bound_generation_id": subject_generation_id})
    if decision.get("key_id") != _MODEL_QUALITY_TRUST_ANCHOR.key_id:
        raise ContractError("external quality decision is bound to another trust anchor")
    unsigned_payload = {
        key: value for key, value in decision.items()
        if key != "review_signature_sha256"
    }
    _MODEL_QUALITY_TRUST_ANCHOR.verify(
        unsigned_payload, signature_hex=decision.get("review_signature_sha256")
    )
    # The report shape (model_quality_report.v2) is unchanged: the decision's
    # signed subject_generation_id is carried by bound_generation_id — proven
    # equal above — so the redundant copy is dropped rather than versioned.
    unsigned_report = {
        **{key: value for key, value in decision.items() if key != "subject_generation_id"},
        "bound_generation_id": subject_generation_id,
        "subject_content_sha256": subject_digest,
    }
    report = {**unsigned_report, "report_checksum_sha256": sha256_json(unsigned_report)}
    ModelContractLoader.validate("model_quality_report", report)
    return report, report["report_checksum_sha256"]


def resolve_subject_quality_decision(
    decision: Any,
    *,
    subject_generation_id: str,
    subject_content_sha256: str,
) -> Any:
    """Resolve a quality decision that may be a per-subject provider.

    cr.md U9: since the reviewer signature now commits to the subject, flows
    that derive the subject generation id internally (publish-time manifests)
    cannot receive a pre-signed static decision — the caller cannot know the
    subject in advance. Such flows accept a provider callable, mirroring the
    research-chain runner protocol: it is invoked with the derived subject and
    must return the signed decision for exactly that subject.

    Providers are arity-adaptive (cr.md U14): a two-argument provider receives
    (subject_generation_id, subject_content_sha256); the research-chain
    runner's legacy one-argument providers receive only the generation id —
    their decisions default the content digest to the generation id, so flows
    whose content digest differs still fail closed at bind time.

    The provider contract is strict (2026-10-10 residual R4): exactly one or
    two positional parameters. A variadic (*args) or three-parameter callable
    used to be misrouted by the raw parameter count — a *args provider was
    invoked with one argument and a three-parameter provider blew up with a
    late TypeError at the call site; both are now rejected up front, as are
    callables whose signature cannot be inspected (the previous silent
    two-argument fallback) and required keyword-only parameters.
    """
    if callable(decision):
        try:
            parameters = tuple(inspect.signature(decision).parameters.values())
        except (TypeError, ValueError) as exc:
            raise ContractError("quality decision provider signature is not inspectable") from exc
        positional = [
            parameter
            for parameter in parameters
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        variadic = any(
            parameter.kind == inspect.Parameter.VAR_POSITIONAL for parameter in parameters
        )
        required_keyword_only = any(
            parameter.kind == inspect.Parameter.KEYWORD_ONLY
            and parameter.default is inspect.Parameter.empty
            for parameter in parameters
        )
        if variadic or required_keyword_only or len(positional) not in (1, 2):
            raise ContractError(
                "quality decision provider must take exactly one or two positional arguments"
            )
        if len(positional) == 2:
            return decision(subject_generation_id, subject_content_sha256)
        return decision(subject_generation_id)
    return decision


class AcceptedFactorIndexContract:
    """Validate contract-only accepted-store queries; never perform reads."""

    def __init__(self) -> None:
        self._verified_generations: set[str] = set()

    def register_verified_generation(self, generation_id: str) -> None:
        if not isinstance(generation_id, str) or not _SHA256.fullmatch(generation_id):
            raise ContractError("invalid factor generation identity")
        self._verified_generations.add(generation_id)

    @staticmethod
    def _validate_cursor(query: dict[str, Any]) -> None:
        ordering = query["ordering"]
        cursor = query.get("pagination", {}).get("after_sort_key")
        if cursor is None:
            return
        if len(cursor) != len(ordering):
            raise ContractError("pagination cursor does not match ordering arity")

    def list(self, query: Mapping[str, Any]) -> list[dict[str, Any]]:
        request = dict(query)
        request.setdefault("pagination", {"limit": 10000})
        validate_model_contract("accepted_factor_index_query", request)
        self._validate_cursor(request)
        requested = request.get("filters", {}).get("generation_id")
        if requested is not None and requested not in self._verified_generations:
            raise ContractError("requested factor generation is not verified as accepted")
        return []

    def index(self, query: Mapping[str, Any]) -> list[dict[str, Any]]:
        return self.list(query)


def resolve_bindings(
    documents: dict[str, dict[str, Any]],
    *,
    universe_root: Path | str | None = None,
) -> dict[str, list[str]]:
    """Validate cross-manifest generation bindings among model contracts."""
    universe_root = Path(universe_root) if universe_root is not None else Path.cwd() / "universes"
    errors: list[str] = []
    def validate_factor_document(generation_id: str, document: Any) -> None:
        if not isinstance(document, dict):
            errors.append(f"invalid factor manifest for generation {generation_id}")
            return
        try:
            # Expression-defined factor sets (alpha158) publish
            # `manifest_version: 2`, which carries `engine_contract` and
            # per-factor `expression`/`qlib_name`. The v1 schema rejects all
            # three, so hardcoding v1 made every v2 partition look invalid even
            # though its identity matched exactly. Select the schema the
            # manifest declares, the same way FactorStore's reader does.
            manifest_version = document.get("manifest_version", 1)
            validate_contract_path(
                Path(__file__).resolve().parents[3]
                / f"config/schemas/manifests/factor_manifest.v{manifest_version}.json",
                document,
            )
            unsigned = {key: value for key, value in document.items() if key != "manifest_digest_sha256"}
            expected_generation, expected_digest = factor_manifest_identities({
                key: value for key, value in unsigned.items() if key != "generation_id"
            })
            if document.get("generation_id") != expected_generation or document.get("manifest_digest_sha256") != expected_digest:
                raise ContractError("factor identity mismatch")
        except ContractError:
            errors.append(f"invalid factor manifest content for generation {generation_id}")

    def validate_universe_document(document: Any, generation_id: str | None) -> None:
        if not isinstance(document, dict):
            errors.append("missing or invalid universe snapshot binding")
            return
        try:
            validate_contract("universe_snapshot.v1.json", document)
            unsigned = {key: value for key, value in document.items() if key != "generation_id"}
            if document.get("generation_id") != adjustment_snapshot_generation(unsigned):
                raise ContractError("universe identity mismatch")
        except ContractError:
            errors.append("invalid universe snapshot content")
            return
        artifact = document.get("members_artifact") or {}
        path = universe_root / document["universe_id"] / document["generation_id"] / artifact.get("path", "")
        try:
            resolved = path.resolve(strict=True)
            root_resolved = universe_root.resolve(strict=True)
            contained = resolved.is_relative_to(root_resolved)
        except (OSError, RuntimeError, ValueError):
            contained = False
        if not contained:
            errors.append("universe member artifact is missing or outside approved store")
        elif file_sha256_bytes(path.read_bytes()) != artifact.get("checksum_sha256"):
            errors.append("universe member artifact checksum mismatch")
        if generation_id and document.get("generation_id") != generation_id:
            errors.append("universe_snapshot_generation_id mismatch")

    dataset = documents.get("model_dataset")
    if dataset:
        label_gen = dataset.get("label_generation_id")
        label = documents.get("label_set")
        if label is None:
            errors.append("missing label_set document")
        else:
            if label.get("generation_id") != label_gen:
                errors.append("label_generation_id mismatch")
            if label.get("name") != dataset.get("label_set_name"):
                errors.append("label_set_name mismatch")
        factor_documents = documents.get("factor_manifests") or {}
        for factor_gen in dataset.get("factor_generation_ids", []):
            if not factor_gen or len(factor_gen) != 64:
                errors.append("invalid factor_generation_id")
            elif factor_gen not in factor_documents:
                errors.append(f"missing factor manifest for generation {factor_gen}")
            else:
                validate_factor_document(factor_gen, factor_documents[factor_gen])
        universe_gen = dataset.get("universe_snapshot_generation_id")
        universe_document = documents.get("universe_snapshot")
        if not universe_gen or len(universe_gen) != 64:
            errors.append("missing or invalid universe snapshot generation")
        else:
            validate_universe_document(universe_document, universe_gen)

    run = documents.get("model_run")
    if run:
        definition_gen = run.get("model_definition_generation_id")
        definition = documents.get("model_definition")
        if definition is None:
            errors.append("missing model_definition document for run")
        elif definition.get("generation_id") != definition_gen:
            errors.append("run.definition_generation_id mismatch")
        dataset_gen = run.get("model_dataset_generation_id")
        if dataset and dataset.get("generation_id") != dataset_gen:
            errors.append("run.dataset_generation_id mismatch")
        export_gen = run.get("qlib_export_generation_id")
        export = documents.get("qlib_dataset_export")
        if export is None or export.get("generation_id") != export_gen:
            errors.append("missing or mismatched run.qlib_export_generation_id")
        receipt_gen = run.get("init_receipt_generation_id")
        receipt_for_run = documents.get("qlib_init_receipt")
        if receipt_for_run is None or receipt_for_run.get("generation_id") != receipt_gen:
            errors.append("missing or mismatched run.init_receipt_generation_id")

    artifact = documents.get("model_artifact")
    if artifact:
        run_content_gen = artifact.get("model_run_content_generation_id")
        if run and run.get("run_content_generation_id") != run_content_gen:
            errors.append("artifact.run_content_generation_id mismatch")

    prediction = documents.get("prediction_set")
    if prediction:
        artifact_gen = prediction.get("model_artifact_generation_id")
        if artifact and artifact.get("generation_id") != artifact_gen:
            errors.append("prediction.artifact_generation_id mismatch")
        input_gen = prediction.get("input_dataset_generation_id")
        if dataset and dataset.get("generation_id") != input_gen:
            errors.append("prediction.input_dataset_generation_id mismatch")

    receipt_doc = documents.get("qlib_init_receipt")
    if receipt_doc:
        export_gen = receipt_doc.get("export_generation_id")
        export_doc = documents.get("qlib_dataset_export")
        if export_doc and export_doc.get("generation_id") != export_gen:
            errors.append("receipt.export_generation_id mismatch")
        if export_doc and receipt_doc.get("export_manifest_digest_sha256") != export_doc.get("manifest_digest_sha256"):
            errors.append("receipt.export_manifest_digest_sha256 mismatch")

    if errors:
        raise ContractError("; ".join(errors))

    return {"resolved_families": sorted(documents.keys()), "errors": []}
