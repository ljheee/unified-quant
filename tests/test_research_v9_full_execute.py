"""Real owning-store inputs for the v9 research execution path."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
import json
import shutil
import hashlib

import pandas as pd

from tests.review_key import REVIEWER_PRIVATE_KEY
from tests.test_research_chain_phase2 import (
    _dataset_quality_decision, _label_quality_decision,
    _prepare_dataset_store, _preprocessing_quality_decision,
    _publish_adjusted_prices, _publish_universe,
)
from tests.test_research_v9_paper import _rebind_v9_request, _v9_request
from uq.contracts.artifacts import QualityReportStore
from uq.contracts.canonical_v2 import file_sha256_bytes
from uq.contracts.index_membership import IndexMembershipStore, build_membership_set
from uq.contracts.model_layer import (
    ModelContractLoader, create_reviewed_quality_decision, research_contract_identities,
)
from uq.factors.partition_set import build_factor_partition_set
from uq.factors.store import factor_generation, _validate_factor_frame
from uq.models.feature_preprocessing import FeaturePreprocessorBuilder
from uq.models.labels import LabelBuilder, adjusted_price_input_checksum
from uq.models.sample_construction import SampleConstructionBuilder, select_training_sample
from uq.research_chain.membership_input import filtered_factor_frame
from uq.research_chain.owning_contracts import (
    FeaturePreprocessingStore, SampleConstructionStore,
)
from uq.research_chain.resolver import ResolvedStageBinding


INSTRUMENTS = ("000001.XSHE", "600000.XSHG", "300001.XSHE")


def _sample_decision(generation: str) -> dict:
    return create_reviewed_quality_decision(
        binding_type="sample_construction_v1", policy="pit_label_join_v1", status="passed",
        checks=[{
            "name": name, "threshold": 0, "observed": 0,
            "level": "error", "result": "passed",
        } for name in (
            "key_reconciliation", "label_join_reconciliation",
            "row_selection_reconciliation", "output_readback",
        )],
        errors=[], warnings=[], producer_code_fingerprint="0" * 64,
        private_key_pem=REVIEWER_PRIVATE_KEY, subject_generation_id=generation,
    )


def _prepare_v9_dataset_inputs(tmp_path: Path, *, instrument_drift: float = 0.0):
    adapter, original_plan, factor_store = _prepare_dataset_store(tmp_path)
    old_factor = next(binding for binding in original_plan.stage_bindings
                      if binding.output_family == "factor_partition")
    _, full_frame = factor_store.read_partition(old_factor.generation_id)
    full_frame = full_frame.replace({
        "INST0": INSTRUMENTS[0], "INST1": INSTRUMENTS[1], "INST2": INSTRUMENTS[2],
    })
    old_partition = factor_store.partition_path(
        input_dataset="bars_daily", input_schema_version="research-v1",
        factor_set="basic", factor_version="1.0.0", partition_date=date(2026, 1, 5),
    )
    shutil.rmtree(old_partition)
    days = [value.date() for value in pd.bdate_range("2026-01-05", periods=20)]
    old_adjusted = tmp_path / "canonical" / "bars_daily" / "research-v1" / "date=2026-01-05"
    shutil.rmtree(old_adjusted)
    adjusted_manifest = _publish_adjusted_prices(
        tmp_path, list(pd.bdate_range("2026-01-05", periods=20)), list(INSTRUMENTS),
        instrument_drift=instrument_drift,
    )
    universe_manifest = _publish_universe(tmp_path, list(INSTRUMENTS))
    adjusted_frame = adapter.adjusted_price_store.read_frame(adjusted_manifest["generation_id"])
    label_input = adjusted_frame[["instrument", "datetime", "close"]].copy()
    label_input["adj_factor"] = 1.0
    label_input["suspended"] = False
    label_input["listing_date"] = pd.Timestamp("2020-01-01", tz="UTC")
    label_input["limit_up"] = False
    label_input["limit_down"] = False
    label_input["delisted"] = False
    extra = pd.bdate_range(days[-1], periods=6)[1:]
    tail = pd.concat([
        label_input[label_input["instrument"] == instrument].iloc[[-1]].assign(datetime=day)
        for instrument in INSTRUMENTS for day in extra
    ], ignore_index=True)
    label_input = pd.concat([label_input, tail], ignore_index=True).sort_values(
        ["instrument", "datetime"], kind="mergesort"
    ).reset_index(drop=True)
    label_manifest, label_output = LabelBuilder(
        name="return_5d", semantic_version="1.0.0"
    ).build_with_frame(label_input, upstream_bindings=[{
        "binding": "adjusted_price", "dataset": "bars_adjusted",
        "schema_version": "adjusted-v1", "partition_date": days[-1].isoformat(),
        "generation_id": adjusted_manifest["generation_id"],
        "data_checksum_sha256": adjusted_price_input_checksum(label_input),
        "visible_cutoff": days[-1].isoformat() + "T15:00:00+08:00",
    }])
    label_dir = tmp_path / "label_sets" / f"generation={label_manifest['generation_id']}"
    label_dir.mkdir(parents=True)
    label_output.to_parquet(label_dir / "data.parquet", index=False)
    (label_dir / "manifest.json").write_text(json.dumps(label_manifest), encoding="utf-8")
    manifests = []
    for day in days:
        frame = full_frame.loc[full_frame["datetime"].dt.date == day].sort_values(
            ["instrument", "datetime"], kind="mergesort"
        ).reset_index(drop=True)
        arguments = {
            "frame": frame, "partition_date": day,
            "input_dataset": "bars_daily", "input_schema_version": "research-v1",
            "upstream_generation_id": "a" * 64, "upstream_data_checksum": "b" * 64,
            "quality_report_checksum": "",
            "upstream_created_at": datetime.combine(
                day, time(14), tzinfo=timezone(timedelta(hours=8))
            ),
            "registry": factor_store.registry,
        }
        generation = factor_generation(**arguments)
        report_dir = QualityReportStore().save(tmp_path, {
            "report_version": 1, "binding_type": "factor_v1",
            "bound_generation_id": generation, "policy": "reject_all", "status": "passed",
            "checks": _validate_factor_frame(
                frame, factor_store.registry.get("basic", "1.0.0")
            )["checks"],
            "errors": [], "warnings": [],
        })
        arguments["quality_report_checksum"] = file_sha256_bytes(
            (report_dir / "report.json").read_bytes()
        )
        arguments.pop("registry")
        factor_store.publish(**arguments)
        manifests.append(factor_store.read_manifest(generation))

    membership = IndexMembershipStore(tmp_path / "membership")
    membership.publish(
        universe_id="research-whitelist", index_code="000985.CSI",
        source="tushare:index_weight:000985.CSI",
        source_fetched_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        snapshot_date=date(2026, 1, 1), publish_lag_days=0,
        trading_days=days,
        members=pd.DataFrame({"instrument": list(INSTRUMENTS)}),
    )
    member_set = build_membership_set(
        membership, universe_id="research-whitelist",
        window_start=days[0], window_end=days[-1], trading_days=days,
    )
    factor_set = build_factor_partition_set(
        factor_store, input_dataset="bars_daily", input_schema_version="research-v1",
        factor_set="basic", factor_version="1.0.0",
        window_start=days[0], window_end=days[-1], trading_days=days,
    )
    request = _v9_request()
    request["window_start_date"] = days[0].isoformat()
    request["window_end_date"] = days[-1].isoformat()
    request["index_membership_binding"].update({
        "universe_id": "research-whitelist", "index_code": "000985.CSI",
        "window_start": days[0].isoformat(), "window_end": days[-1].isoformat(),
        "set_digest_sha256": member_set["set_digest_sha256"],
    })
    request["factor_partition_set_binding"].update({
        "window_start": days[0].isoformat(), "window_end": days[-1].isoformat(),
        "set_digest_sha256": factor_set["set_digest_sha256"],
    })
    for field, manifest in (
        ("universe_snapshot_binding", universe_manifest),
        ("adjusted_price_binding", adjusted_manifest),
        ("label_binding", label_manifest),
    ):
        request[field]["generation_id"] = manifest["generation_id"]
        if "manifest_digest_sha256" in request[field]:
            request[field]["manifest_digest_sha256"] = manifest.get(
                "manifest_digest_sha256", manifest["generation_id"]
            )
        if "data_checksum_sha256" in request[field]:
            request[field]["data_checksum_sha256"] = manifest["data_checksum_sha256"]
    request["factor_binding"].update({
        "generation_id": manifests[0]["generation_id"],
        "manifest_digest_sha256": manifests[0]["manifest_digest_sha256"],
    })
    portfolio = request["portfolio_definition_template"]
    portfolio["weight_scheme"] = "top_n_equal_weight"
    portfolio["scheme_parameters"] = {"n": 2}
    portfolio["risk_model_binding"] = None
    portfolio["constraints"]["max_single_weight"] = 0.6
    portfolio["universe_snapshot_generation_id"] = universe_manifest["generation_id"]
    portfolio["template_generation_id"] = "0" * 64
    portfolio["template_manifest_digest_sha256"] = "0" * 64
    portfolio["template_generation_id"], portfolio["template_manifest_digest_sha256"] = (
        research_contract_identities(portfolio, schema_name="portfolio_definition_template")
    )
    model = request["model_definition_template"]
    model["hyperparameters"] = {
        "n_estimators": 4, "num_leaves": 3, "learning_rate": 0.1,
        "min_child_samples": 1,
    }
    model["template_generation_id"] = model["template_manifest_digest_sha256"] = "0" * 64
    model["template_generation_id"], model["template_manifest_digest_sha256"] = (
        research_contract_identities(model, schema_name="model_definition_template")
    )
    request["dataset_policy_template"]["split_policy"]["splits"] = [
        {"name": "train", "start_date": "2026-01-05", "end_date": "2026-01-07"},
        {"name": "validation", "start_date": "2026-01-19", "end_date": "2026-01-19"},
        {"name": "test", "start_date": "2026-01-29", "end_date": "2026-01-29"},
    ]
    paper = request["paper_execution_template"]
    paper["paper_window_start_date"] = "2026-01-29"
    paper["paper_window_end_date"] = "2026-01-30"
    for field in ("market_data_binding", "calendar_binding", "suspension_binding"):
        paper[field]["window_start"] = "2026-01-29"
        paper[field]["window_end"] = "2026-01-30"

    factor_frame = filtered_factor_frame(
        request, membership_store=membership, factor_store=factor_store, trading_days=days,
    )
    label_manifest, labels = adapter.label_store.read_frame(label_manifest["generation_id"])
    selected, dropped_rows, dropped_labels = select_training_sample(
        factor_frame, labels, ordered_features=["volume_ratio_20d"],
        missing_policy="fail_closed",
    )
    sample_manifest = SampleConstructionBuilder(
        sample_name="v9-integration", semantic_version="1.0.0",
    ).build(
        selected, window_start=days[0].isoformat(), window_end=days[-1].isoformat(),
        source_factor_set="basic", source_factor_version="1.0.0",
        source_factor_generation_ids=[item["generation_id"] for item in manifests],
        source_factor_partition_set_digest_sha256=factor_set["set_digest_sha256"],
        source_label_set_name=label_manifest["name"],
        source_label_generation_id=label_manifest["generation_id"],
        source_label_manifest_digest_sha256=label_manifest["manifest_digest_sha256"],
        source_label_data_checksum_sha256=label_manifest["data_checksum_sha256"],
        source_universe_snapshot_generation_id=universe_manifest["generation_id"],
        source_index_membership_set_digest_sha256=member_set["set_digest_sha256"],
        ordered_features=["volume_ratio_20d"], missing_policy="fail_closed",
        rows_before_selection=len(factor_frame), dropped_rows=dropped_rows,
        dropped_labels=dropped_labels,
    )
    sample = SampleConstructionStore(tmp_path / "governed").publish(
        sample_manifest, selected,
        quality_decision=_sample_decision(sample_manifest["generation_id"]),
    )
    old_preprocessing = next(item for item in original_plan.stage_bindings
                             if item.output_family == "feature_preprocessing")
    original_preprocessing = adapter.preprocessing_store.read_manifest(
        old_preprocessing.generation_id
    )
    input_schema = adapter.feature_schema_store.read_schema(
        original_preprocessing["input_feature_schema_generation_id"]
    )
    output_schema = adapter.feature_schema_store.read_schema(
        original_preprocessing["output_feature_schema_generation_id"]
    )
    selected_features = selected[["instrument", "datetime", "volume_ratio_20d"]]
    builder = FeaturePreprocessorBuilder(
        preprocess_name="research-standardized-v1", semantic_version="1.0.0",
        transform="standardize_cross_section", min_group_observations=2,
    )
    transformed = builder.transform(selected_features)
    preprocessing = builder.build(
        selected_features, transformed, input_factor_set="basic",
        input_factor_version="1.0.0",
        input_factor_generation_ids=[item["generation_id"] for item in manifests],
        ordered_features=["volume_ratio_20d"], input_feature_schema=input_schema,
        output_feature_schema=output_schema,
    )
    preprocessing = FeaturePreprocessingStore(tmp_path / "governed").publish(
        preprocessing, quality_decision=_preprocessing_quality_decision()(
            preprocessing["generation_id"]
        ),
    )
    request["feature_preprocessing_binding"].update({
        "generation_id": preprocessing["generation_id"],
        "manifest_digest_sha256": preprocessing["manifest_digest_sha256"],
    })
    request["sample_construction_binding"].update({
        "generation_id": sample["generation_id"],
        "manifest_digest_sha256": sample["manifest_digest_sha256"],
    })
    _rebind_v9_request(request)
    bindings = tuple(
        ResolvedStageBinding(
            stage="factor_computation" if family in {"factor_partition", "universe_snapshot"}
                  else "dataset_preparation", output_family=family,
            generation_id=manifest["generation_id"],
            manifest_digest_sha256=manifest.get(
                "manifest_digest_sha256", manifest["generation_id"]
            ),
            data_checksum_sha256=(
                manifest["members_artifact"]["checksum_sha256"]
                if family == "universe_snapshot" else
                manifest["output_frame_sha256"]
                if family == "feature_preprocessing" else
                manifest["data_checksum_sha256"]
            ),
        )
        for family, manifest in (
            ("factor_partition", manifests[0]),
            ("universe_snapshot", adapter.universe_store.read_manifest(universe_manifest["generation_id"])),
            ("adjusted_price_dataset", adjusted_manifest),
            ("label_set", label_manifest),
            ("feature_preprocessing", preprocessing),
            ("sample_construction", sample),
        )
    )
    adapter.membership_store = membership
    adapter.trading_calendar = days
    adapter.sample_construction_store = SampleConstructionStore(tmp_path / "governed")
    plan = replace(
        original_plan, request=request, request_manifest_digest_sha256=request["manifest_digest_sha256"],
        stage_plan_sha256=request["stage_plan_sha256"], stage_bindings=bindings,
    )
    return adapter, plan, sample


def test_v9_dataset_stage_uses_governed_daily_factor_and_sample_sets(tmp_path):
    adapter, plan, sample = _prepare_v9_dataset_inputs(tmp_path)
    ModelContractLoader.validate("research_run_request_v9", plan.request)
    result = adapter.run(
        plan,
        runner_identity={
            "code_fingerprint": "0" * 64, "environment_profile": "locked-test",
            "lock_digest_sha256": "0" * 64,
        },
        quality_decision=_dataset_quality_decision(),
        preprocessing_quality_decision=_preprocessing_quality_decision()(
            plan.request["feature_preprocessing_binding"]["generation_id"]
        ),
        label_quality_decision=_label_quality_decision()(
            plan.request["label_binding"]["generation_id"]
        ),
        sample_construction_quality_decision=_sample_decision(sample["generation_id"]),
        created_at="2026-01-30T07:00:00+00:00",
    )
    assert result.manifest["row_count"] == 60
    assert result.manifest["split_policy"]["splits"][-1]["name"] == "test"


def _prepare_execution_inputs(tmp_path: Path, adapter, plan):
    from tests.test_backtest_execution_facts import publish_raw
    from tests.test_backtest_v4_corporate_action_engine import MODEL
    from tests.test_paper_execution_research_stage_runner import _risk_source
    from tests.test_paper_execution_v2_stores import _review
    from tests.test_research_chain_phase4 import _config_decision
    from uq.backtest.corporate_actions import (
        ACTION_EVENT_COLUMNS, dividend_coverage_row, rights_issue_coverage_row,
    )
    from uq.backtest.execution_facts import ExecutionFactsStore, RawExecutionPriceStore, facts_binding
    from uq.execution.market_dataset_publisher import MarketDatasetPublisher
    from uq.execution.market_source import PublishedPaperV4MarketData
    from uq.execution.stores import (
        ExecutionConfigV2Store, ExecutionResultV2Store,
        OrderPlanV2Store, PaperPortfolioStateV2Store,
    )
    from uq.execution.v4_stage_adapter import PaperV4StageAdapter
    from uq.research_chain.owning_contracts import BacktestConfigStore, BacktestMarketDatasetStore

    dates = ["2026-01-29", "2026-01-30"]
    first, last = map(date.fromisoformat, dates)
    prices = pd.DataFrame([
        {"date": day, "instrument": instrument, "open": 10.0,
         "close": 10.0, "volume": 100000.0}
        for day in dates for instrument in INSTRUMENTS
    ]).set_index(["date", "instrument"])
    publish_raw(tmp_path, prices)
    price_binding, _ = RawExecutionPriceStore(tmp_path).read_window(dates[0], dates[-1])
    facts_frame = pd.DataFrame([
        {"date": day, "instrument": instrument,
         "visible_at": day + "T01:00:00+00:00", "board": "main",
         "is_st": False, "suspended": False, "has_price_limit": True,
         "limit_up": 11.0, "limit_down": 9.0, "limit_reference_price": 10.0,
         "raw_previous_close": 10.0, "buy_lot": 100, "min_buy_shares": 100,
         "sell_lot": 100, "industry": "finance"}
        for day in dates for instrument in INSTRUMENTS
    ])
    facts = facts_binding(ExecutionFactsStore(tmp_path).publish(
        facts_frame, source_id="v9-synthetic", source_approval_ref="test-only",
    ))
    market_store = BacktestMarketDatasetStore(tmp_path)
    common = {"window_start": first, "window_end": last,
              "sources": {"fixture": "v9-synthetic"}, "producer": "test"}
    calendar = market_store.publish(
        pd.DataFrame({"date": dates, "instrument": ["__calendar__"] * 2}),
        dataset_type="calendar", **common,
    )
    suspension = market_store.publish(pd.DataFrame([
        {"date": day, "instrument": instrument, "suspended": False}
        for day in dates for instrument in INSTRUMENTS
    ]), dataset_type="suspension", **common)
    events = market_store.publish(pd.DataFrame([
        rights_issue_coverage_row(start_date=dates[0], end_date=dates[-1],
                                  source_approval_ref="test-rights"),
        dividend_coverage_row(start_date=dates[0], end_date=dates[-1],
                              source_approval_ref="test-dividends"),
    ], columns=ACTION_EVENT_COLUMNS), dataset_type="corporate_action_events", **common)
    universe = adapter.universe_store.read_manifest(
        plan.request["universe_snapshot_binding"]["generation_id"]
    )
    config = {
        "contract_version": 4, "schema_version": "1.0.0",
        "backtest_name": "v9-synthetic", "start_date": dates[0], "end_date": dates[-1],
        "execution_model": {"type": "daily_t1_open",
            "sellable_quantity_rule": "prior_day_holding_only",
            "lot_rule_source": "execution_facts", "volume_participation_cap": 0.5,
            "fill_rate_multiplier": 1.0, "rebalance_every_n_sessions": 1},
        "cost_model": {"commission_bps": 0.0, "stamp_duty_bps": 0.0,
            "slippage_bps": 0.0, "minimum_commission_cny": 0.0,
            "commission_basis": "executed_notional", "fee_rounding": "half_up_cent",
            "impact_model": {"type": "linear", "coefficient_bps": 0.0,
                             "maximum_bps": 0.0}},
        "limit_rules": {"type": "published_daily_price_bands",
                        "price_basis": "raw_unadjusted_cny"},
        "calendar_binding": {"generation_id": calendar["generation_id"],
                             "checksum_sha256": calendar["data_checksum_sha256"]},
        "price_source_binding": price_binding,
        "universe_binding": {"snapshot_generation_id": universe["generation_id"]},
        "initial_capital": 1000000.0,
        "run_id": "00000000-0000-4000-8000-000000000000",
        "created_at": "1970-01-01T00:00:00+00:00",
        "quality_report_checksum_sha256": "0" * 64,
        "generation_id": "0" * 64, "manifest_digest_sha256": "0" * 64,
        "corporate_action_binding": {"dataset_type": "corporate_action_events",
            "dataset_generation_id": events["generation_id"],
            "data_checksum_sha256": events["data_checksum_sha256"]},
        "corporate_action_model": MODEL,
        "suspension_binding": {"dataset_generation_id": suspension["generation_id"],
            "data_checksum_sha256": suspension["data_checksum_sha256"]},
        "execution_facts_binding": facts,
        "risk_constraints": {"max_single_weight": 0.6,
            "max_industry_weight": None, "max_turnover": None, "cash_reserve": 0.0},
    }
    config = BacktestConfigStore(tmp_path).publish(
        config, quality_decision=_config_decision(),
    )
    plan.request["backtest_config_binding"].update({
        "generation_id": config["generation_id"],
        "manifest_digest_sha256": config["manifest_digest_sha256"],
    })
    paper_publisher = MarketDatasetPublisher(tmp_path / "market")
    paper_publisher.publish_calendar_snapshot(
        partition_date=last, window_start=first, window_end=last,
        sessions=[first, last], primary_source="v9-synthetic",
        independent_source="independent-test",
    )
    source = tmp_path / "v9-paper-bars.parquet"
    for day in dates:
        paper_publisher.publish_suspension_snapshot(
            partition_date=date.fromisoformat(day), window_start=first,
            window_end=last,
            frame=pd.DataFrame({"instrument": pd.Series([], dtype="string")}),
        )
        frame = pd.DataFrame([
            {"date": day, "instrument": instrument, "open": 10.0,
             "high": 10.5, "low": 9.5, "close": 10.0,
             "volume": 100000.0, "status": "trading",
             "limit_up": 11.0, "limit_down": 9.0}
            for instrument in INSTRUMENTS
        ])
        frame.to_parquet(source, index=False)
        paper_publisher.publish_bars_partition(
            partition_date=date.fromisoformat(day), window_start=first,
            window_end=last, source_data_path=source,
            source_generation_id="a" * 64,
            source_data_checksum_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            columns=list(frame.columns), row_count=len(frame),
        )
    paper_market = PublishedPaperV4MarketData(
        paper_publisher, window_start=first, window_end=last,
        action_root=tmp_path, action_generation_id=events["generation_id"],
        action_checksum_sha256=events["data_checksum_sha256"],
        action_calendar_generation_id=calendar["generation_id"],
        action_calendar_checksum_sha256=calendar["data_checksum_sha256"],
        execution_facts_binding=facts,
    )
    paper = plan.request["paper_execution_template"]
    paper["market_data_binding"] = paper_market.bindings()["bars_daily_v2"]
    paper["calendar_binding"] = paper_market.bindings()["trading_calendar_snapshot_v1"]
    paper["suspension_binding"] = paper_market.bindings()["suspension_snapshot_v1"]
    paper["corporate_action_binding"] = paper_market.v4_action_binding()
    paper["action_calendar_binding"] = paper_market.v4_action_calendar_binding()
    paper["execution_facts_binding"] = paper_market.v4_execution_facts_binding()
    paper["risk_policy_binding"] = json.loads(
        (Path(__file__).resolve().parents[1] /
         "config/schemas/fixtures/paper-execution/risk_decision-valid.json").read_text(
            encoding="utf-8"
        )
    )["risk_policy_binding"]
    _rebind_v9_request(plan.request)
    stores = {"config_store": ExecutionConfigV2Store,
              "plan_store": OrderPlanV2Store,
              "result_store": ExecutionResultV2Store,
              "state_store": PaperPortfolioStateV2Store}
    paper_adapter = PaperV4StageAdapter(paper, market=paper_market, **{
        name: cls(tmp_path / "paper-execution", action_root=tmp_path,
                  market_root=tmp_path / "market")
        for name, cls in stores.items()
    })
    plan = replace(plan, request_manifest_digest_sha256=plan.request["manifest_digest_sha256"],
        stage_bindings=plan.stage_bindings + (ResolvedStageBinding(
            stage="backtest_execution", output_family="backtest_config",
            generation_id=config["generation_id"],
            manifest_digest_sha256=config["manifest_digest_sha256"],
            data_checksum_sha256=config["price_source_binding"]["set_digest_sha256"],
        ),))
    return plan, paper_adapter, _risk_source(), _review


def _execution_decisions(factor_manifest):
    from tests.test_research_chain_phase2 import _factor_quality_decision
    from tests.test_research_chain_phase3 import (
        artifact_decision, export_decision, prediction_decision,
        receipt_decision, run_decision,
    )
    from tests.test_research_chain_phase4 import (
        _config_decision, _definition_decision, _result_decision,
        _weights_decision,
    )
    from tests.test_research_chain_phase5 import _research_result_decision
    from tests.test_paper_execution_v2_stores import _review

    return {
        "factor_partition": _factor_quality_decision(factor_manifest),
        "label_set": _label_quality_decision(),
        "feature_preprocessing": _preprocessing_quality_decision(),
        "sample_construction": _sample_decision,
        "model_dataset": _dataset_quality_decision(),
        "qlib_dataset_export": export_decision(),
        "qlib_init_receipt": receipt_decision(),
        "model_run": run_decision(),
        "model_artifact": artifact_decision,
        "prediction_set": prediction_decision(),
        "portfolio_definition": _definition_decision,
        "target_weights": _weights_decision(),
        "backtest_config": _config_decision(),
        "backtest_result": _result_decision(),
        "execution_config_v2": lambda generation: _review("execution_config_v2", generation),
        "order_plan_v2": lambda generation: _review("order_plan_v2", generation),
        "execution_result_v2": lambda generation: _review("execution_result_v2", generation),
        "paper_portfolio_state_v2": lambda generation: _review("paper_portfolio_state_v2", generation),
        "execution_config": lambda generation: _review("execution_config_v2", generation),
        "order_plan": lambda generation: _review("order_plan_v2", generation),
        "execution_result": lambda generation: _review("execution_result_v2", generation),
        "paper_portfolio_state": lambda generation: _review("paper_portfolio_state_v2", generation),
        "research_run_result": _research_result_decision,
    }


def test_v9_full_execute_reaches_backtest_and_paper_owning_stores(tmp_path):
    import pytest
    pytest.importorskip("qlib")
    from tests.test_research_chain_phase5 import _build_runner
    from uq.contracts.factor_governance import FactorRegistry
    from uq.factors.store import FactorStore
    from uq.research_chain.resolver import FileResearchRunStore

    adapter, plan, _ = _prepare_v9_dataset_inputs(tmp_path)
    plan, paper_adapter, risk_source, _ = _prepare_execution_inputs(
        tmp_path, adapter, plan,
    )
    ModelContractLoader.validate("research_run_request_v9", plan.request)
    factor_store = FactorStore(tmp_path, FactorRegistry(Path(__file__).resolve().parents[1]))
    factor_manifest = factor_store.read_manifest(
        plan.request["factor_binding"]["generation_id"]
    )
    run_store = FileResearchRunStore(tmp_path)
    runner = _build_runner(tmp_path, adapter, factor_store, run_store)
    runner.paper_adapter = paper_adapter
    outcome = runner.execute(
        plan,
        runner_identity={"code_fingerprint": "0" * 64,
                         "environment_profile": "locked-test",
                         "lock_digest_sha256": "0" * 64},
        quality_decisions=_execution_decisions(factor_manifest),
        scores_by_decision_date=None,
        decision_dates=["2026-01-29"],
        paper_risk_decision_source=risk_source,
        created_at="2026-01-30T07:00:00+00:00",
    )
    assert outcome.result_manifest["final_status"] == "passed"
    assert runner.model_adapter.last_result.definition["algorithm"] == "qlib_lightgbm"
    assert runner.backtest_adapter.last_result.config_manifest["contract_version"] == 4
    paper_bindings = outcome.result_manifest["stage_records"][-2]["output_bindings"]
    assert {row["output_family"] for row in paper_bindings} == {
        "execution_config", "order_plan", "execution_result", "paper_portfolio_state",
    }
    state_binding = next(row for row in paper_bindings
                         if row["output_family"] == "paper_portfolio_state")
    state, _ = paper_adapter.state_store.read(state_binding["generation_id"])
    assert state["contract_version"] == 2
    assert state["state_date"] == "2026-01-30"


def _cli_input_envelopes(decisions):
    from uq.contracts.model_layer import bind_reviewed_quality_decision

    result = {"factor_v1": decisions["factor_partition"]}
    for family, binding_type in (
        ("label_set", "label_set_v1"),
        ("feature_preprocessing", "feature_preprocessing_v1"),
        ("sample_construction", "sample_construction_v1"),
        ("backtest_config", "backtest_config_v1"),
    ):
        def envelope(generation, *, family=family, binding_type=binding_type):
            report, checksum = bind_reviewed_quality_decision(
                decisions[family](generation), binding_type=binding_type,
                subject_generation_id=generation,
            )
            return {
                "contract_version": 1, "schema_version": "1.0.0",
                "binding_type": binding_type,
                "subject_generation_id": generation,
                "subject_manifest_digest_sha256": generation,
                "owning_report": report,
                "decision_checksum_sha256": checksum,
                "provider_id": "external-model-quality-reviewer-v1",
                "trust_anchor_id": report["key_id"],
            }
        result[binding_type] = envelope
    return result


def _cli_risk_documents(tmp_path: Path):
    from uq.risk.contracts import (
        build_risk_review_decision, risk_contract_identities, risk_policy_draft_subject,
    )
    policy = json.loads((Path(__file__).resolve().parents[1] /
        "config/schemas/fixtures/risk/risk_policy-valid.json").read_text(encoding="utf-8"))
    policy["effective_from"] = "2026-01-01"
    review = build_risk_review_decision(
        review_type="risk_policy_activation", subject=risk_policy_draft_subject(policy),
        schema_name="risk_policy", review_status="approved",
        reviewer="repository-owner", errors=[], warnings=[],
        private_key_pem=REVIEWER_PRIVATE_KEY,
    )
    policy["approval_binding"] = {
        "family": "risk_review_decision_v1",
        "review_generation_id": review["generation_id"],
        "review_manifest_digest_sha256": review["manifest_digest_sha256"],
    }
    policy["generation_id"], policy["manifest_digest_sha256"] = risk_contract_identities(
        policy, schema_name="risk_policy"
    )
    path = tmp_path / "v9-risk-documents.json"
    path.write_text(json.dumps({"policy": policy, "policy_review": review}), encoding="utf-8")
    return path, policy


def test_v9_cli_execute_uses_real_resolver_and_paper_risk_source(tmp_path):
    import pytest
    pytest.importorskip("qlib")
    from uq.contracts.factor_governance import FactorRegistry
    from uq.factors.store import FactorStore
    from uq.execution.market_dataset_publisher import MarketDatasetPublisher
    from uq.research_chain.cli import _execute
    from uq.research_chain.provenance import capture_environment

    project_root = Path(__file__).resolve().parents[1]
    adapter, plan, _ = _prepare_v9_dataset_inputs(tmp_path)
    plan, _, _, _ = _prepare_execution_inputs(tmp_path, adapter, plan)
    days = [value.date() for value in pd.bdate_range("2026-01-05", periods=18)]
    MarketDatasetPublisher(tmp_path / "market").publish_calendar_snapshot(
        partition_date=days[-1], window_start=days[0], window_end=days[-1],
        sessions=days, primary_source="v9-synthetic",
        independent_source="independent-test",
    )
    risk_path, policy = _cli_risk_documents(tmp_path)
    plan.request["paper_execution_template"]["risk_policy_binding"] = {
        "family": "risk_policy_v1",
        "generation_id": policy["generation_id"],
        "manifest_digest_sha256": policy["manifest_digest_sha256"],
    }
    environment = capture_environment(project_root)
    plan.request["environment"]["code_fingerprint"] = environment["code_fingerprint"]
    plan.request["environment"]["environment_lock_digest_sha256"] = (
        environment["environment_lock_digest_sha256"]
    )
    _rebind_v9_request(plan.request)
    factor_manifest = FactorStore(tmp_path, FactorRegistry(project_root)).read_manifest(
        plan.request["factor_binding"]["generation_id"]
    )
    decisions = _execution_decisions(factor_manifest)
    result = _execute(
        plan.request,
        decisions_document={
            "quality_decisions": decisions,
            "request_quality_decisions": _cli_input_envelopes(decisions),
        },
        scores_document=None, project_root=project_root, data_root=tmp_path,
        membership_root=tmp_path / "membership",
        market_dataset_root=tmp_path / "market",
        paper_risk_documents_path=risk_path, qlib_kernels=1,
    )
    assert result["status"] == "published"
    assert result["final_status"] == "passed"


def test_v9_command_line_executes_with_external_decision_provider(tmp_path, capsys):
    import pytest
    import sys
    pytest.importorskip("qlib")
    from uq.execution.market_dataset_publisher import MarketDatasetPublisher
    from uq.research_chain.cli import uq_research_run
    from uq.research_chain.provenance import capture_environment

    project_root = Path(__file__).resolve().parents[1]
    adapter, plan, _ = _prepare_v9_dataset_inputs(tmp_path)
    plan, _, _, _ = _prepare_execution_inputs(tmp_path, adapter, plan)
    days = [value.date() for value in pd.bdate_range("2026-01-05", periods=18)]
    MarketDatasetPublisher(tmp_path / "market").publish_calendar_snapshot(
        partition_date=days[-1], window_start=days[0], window_end=days[-1],
        sessions=days, primary_source="v9-synthetic",
        independent_source="independent-test",
    )
    risk_path, policy = _cli_risk_documents(tmp_path)
    plan.request["paper_execution_template"]["risk_policy_binding"] = {
        "family": "risk_policy_v1", "generation_id": policy["generation_id"],
        "manifest_digest_sha256": policy["manifest_digest_sha256"],
    }
    environment = capture_environment(project_root)
    plan.request["environment"].update({
        "code_fingerprint": environment["code_fingerprint"],
        "environment_lock_digest_sha256": environment["environment_lock_digest_sha256"],
    })
    _rebind_v9_request(plan.request)
    request_path = tmp_path / "v9-request.json"
    request_path.write_text(json.dumps(plan.request), encoding="utf-8")
    provider_script = tmp_path / "v9-review-provider.py"
    provider_script.write_text("""
import argparse
import inspect
import json
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--root', type=Path, required=True)
parser.add_argument('--project-root', type=Path, required=True)
parser.add_argument('--factor-generation-id', required=True)
parser.add_argument('--binding-type', required=True)
parser.add_argument('--subject-generation-id', required=True)
parser.add_argument('--subject-manifest-digest-sha256')
parser.add_argument('--output-family', required=True)
parser.add_argument('--provider-config-ref')
args = parser.parse_args()
sys.path.insert(0, str(args.project_root))
from tests.test_research_v9_full_execute import _execution_decisions
from uq.contracts.factor_governance import FactorRegistry
from uq.factors.store import FactorStore
factor_store = FactorStore(args.root, FactorRegistry(args.project_root))
factor = factor_store.read_manifest(args.factor_generation_id)
decisions = _execution_decisions(factor)
binding_families = {
    'factor_v1': 'factor_partition', 'label_set_v1': 'label_set',
    'feature_preprocessing_v1': 'feature_preprocessing',
    'sample_construction_v1': 'sample_construction',
    'backtest_config_v1': 'backtest_config',
}
decision = decisions.get(args.binding_type, decisions.get(
    args.output_family or binding_families.get(args.binding_type, '')
))
if decision is None:
    raise SystemExit(f'no decision for {args.binding_type}')
if callable(decision):
    required = [parameter for parameter in inspect.signature(decision).parameters.values()
                if parameter.default is inspect.Parameter.empty]
    decision = decision(
        args.subject_generation_id, args.subject_manifest_digest_sha256
    ) if len(required) > 1 else decision(args.subject_generation_id)
print(json.dumps(decision))
""", encoding="utf-8")
    provider_path = tmp_path / "v9-provider.json"
    provider_path.write_text(json.dumps({
        "provider_id": "external-model-quality-reviewer-v1",
        "provider_config_ref": "v9-synthetic-test",
        "provider_command": [
            sys.executable, str(provider_script), "--root", str(tmp_path),
            "--project-root", str(project_root),
            "--factor-generation-id", plan.request["factor_binding"]["generation_id"],
        ],
    }), encoding="utf-8")
    exit_code = uq_research_run([
        "--project-root", str(project_root), "--data-root", str(tmp_path),
        "--mode", "execute", "--request-json", str(request_path),
        "--decision-provider-json", str(provider_path),
        "--membership-root", str(tmp_path / "membership"),
        "--market-dataset-root", str(tmp_path / "market"),
        "--paper-risk-documents-json", str(risk_path), "--qlib-kernels", "1",
    ])
    captured = capsys.readouterr().out
    output = json.loads(captured.strip().splitlines()[-1])
    assert exit_code == 0, output
    assert output["status"] == "published"
    assert output["final_status"] == "passed"


def test_execute_requires_one_quality_review_source(tmp_path, capsys):
    from uq.research_chain.cli import uq_research_run

    request_path = tmp_path / "request.json"
    request_path.write_text("{}", encoding="utf-8")
    exit_code = uq_research_run([
        "--project-root", str(Path(__file__).resolve().parents[1]),
        "--data-root", str(tmp_path), "--mode", "execute",
        "--request-json", str(request_path),
    ])
    assert exit_code == 3
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "configuration_failure"
    assert output["errors"] == [
        "execute mode requires --quality-decisions-json or --decision-provider-json"
    ]
