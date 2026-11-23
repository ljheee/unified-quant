"""Validation diagnostics over immutable, non-PIT-qualified financial candidates."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from ..contracts.gate_contracts import sha256_json, validate_contract
from ..errors import ContractError
from ..research_chain.provenance import capture_environment
from ..models.tushare_financial_candidates import financial_factor_rows_sha256
from .factor_screening import screen_factor_panel
from .metrics import session_dates


FEATURES = ("profit_cash_conversion", "revenue_growth_yoy", "debt_to_assets")
PANEL_COLUMNS = [
    "decision_date", "instrument", "report_period", "statement_announced_on",
    *FEATURES, "source_status",
]


def build_financial_candidate_screen_report(
    *, candidate_manifest: dict[str, Any], factor_panel: pd.DataFrame,
    label_manifest: dict[str, Any], labels: pd.DataFrame,
    project_root: Path | str, top_n: int = 30,
    correlation_threshold: float = 0.90, hac_lags: int | None = None,
    cost_proxy_bps_per_one_way_turnover: float | None = None,
    backtest_cost_binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recompute IC and cost proxies without promoting backfilled statements."""
    validate_contract("tushare_financial_factor_candidate.v1.json", candidate_manifest)
    generation = candidate_manifest["generation_id"]
    if sha256_json({key: value for key, value in candidate_manifest.items()
                    if key != "generation_id"}) != generation:
        raise ContractError("financial candidate identity mismatch")
    if (not isinstance(factor_panel, pd.DataFrame) or factor_panel.empty
            or factor_panel.columns.tolist() != PANEL_COLUMNS
            or len(factor_panel) != candidate_manifest["factor_artifact"]["row_count"]):
        raise ContractError("financial candidate factor panel differs from manifest")
    if financial_factor_rows_sha256(factor_panel) != candidate_manifest["factor_rows_sha256"]:
        raise ContractError("financial candidate factor rows differ from manifest")
    dates = session_dates(factor_panel["decision_date"].tolist(), label="financial candidate dates")
    calendar = candidate_manifest["calendar_sessions"]
    declared = [row["session_date"] for row in calendar]
    if declared != sorted(set(declared)) or sorted(set(dates)) != declared:
        raise ContractError("financial candidate dates differ from bound calendar")
    for row in factor_panel.itertuples(index=False):
        status = row.source_status
        if status == "historical_provider_vintage_unverified":
            if (not isinstance(row.statement_announced_on, str)
                    or row.statement_announced_on >= row.decision_date
                    or not isinstance(row.report_period, str)
                    or row.report_period >= row.statement_announced_on):
                raise ContractError("financial candidate announcement timing is invalid")
        elif status in {"no_common_visible_report", "unsupported_company_type"}:
            if (not pd.isna(row.report_period) or not pd.isna(row.statement_announced_on)
                    or any(not pd.isna(getattr(row, name)) for name in FEATURES)):
                raise ContractError("unavailable financial row carries factor values")
        else:
            raise ContractError("financial candidate source status is invalid")
    horizon = label_manifest.get("horizon_trading_days")
    if type(horizon) is not int or horizon < 1:
        raise ContractError("financial candidate label horizon is invalid")
    label = {
        "generation_id": label_manifest.get("generation_id"),
        "manifest_digest_sha256": label_manifest.get("manifest_digest_sha256"),
        "data_checksum_sha256": label_manifest.get("data_checksum_sha256"),
        "formula_sha256": label_manifest.get("formula_sha256"),
        "horizon_sessions": horizon,
    }
    if any(not isinstance(label[name], str) or len(label[name]) != 64
           for name in ("generation_id", "manifest_digest_sha256",
                        "data_checksum_sha256", "formula_sha256")):
        raise ContractError("financial candidate label identity is incomplete")
    if (cost_proxy_bps_per_one_way_turnover is None) != (backtest_cost_binding is None):
        raise ContractError("financial candidate cost proxy needs a reviewed config binding")
    cost_binding = (dict(backtest_cost_binding) | {
        "cost_proxy_bps_per_one_way_turnover": cost_proxy_bps_per_one_way_turnover,
    } if backtest_cost_binding is not None else None)
    metrics = screen_factor_panel(
        factor_panel, labels, features=FEATURES, calendar_dates=declared,
        horizon_sessions=horizon, top_n=top_n,
        correlation_threshold=correlation_threshold, hac_lags=hac_lags,
        cost_proxy_bps_per_one_way_turnover=cost_proxy_bps_per_one_way_turnover,
    )
    environment = capture_environment(project_root)
    report: dict[str, Any] = {
        "record_version": 1,
        "kind": "tushare_financial_candidate_screen_report",
        "publication_scope": "diagnostic_only_no_factor_selection",
        "strict_pit_eligible": False,
        "historical_vintage_verified": False,
        "source_coverage_verified": False,
        "window": {"start_date": declared[0], "end_date": declared[-1],
                   "session_count": len(declared)},
        "input_bindings": {
            "candidate_bundle": {
                "generation_id": generation,
                "factor_checksum_sha256": candidate_manifest["factor_artifact"]["checksum_sha256"],
                "source_lineage_sha256": sha256_json(candidate_manifest["source_snapshots"]),
            },
            "label": label,
            "calendar": {"session_dates": declared, "binding_sha256": sha256_json(calendar)},
            "backtest_cost_config": cost_binding,
        },
        "environment_binding": {
            "code_fingerprint": environment["code_fingerprint"],
            "environment_lock_digest_sha256": environment["environment_lock_digest_sha256"],
        },
        "protocol": metrics["protocol"] | {
            "availability_policy": candidate_manifest["availability_policy"],
            "research_source_strict_pit_eligible": False,
        },
        "feature_summary": metrics["summary"],
        "pairwise_collinearity": metrics["pairwise_collinearity"],
        "daily": metrics["daily"],
    }
    report["generation_id"] = sha256_json(report)
    validate_contract("tushare_financial_candidate_screen_report.v1.json", report)
    return report
