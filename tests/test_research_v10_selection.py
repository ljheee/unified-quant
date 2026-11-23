"""The signed selection must govern the v10 research model and result."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest

from tests.test_lightgbm_selection import _manifest
from tests.test_lightgbm_selection_store import _passed_store, _selection_decision
from tests.test_research_v9_full_execute import (
    _execution_decisions, _prepare_execution_inputs, _prepare_v9_dataset_inputs,
)
from tests.test_research_v9_paper import _v9_request
from tests.test_research_chain_phase2 import _dataset_quality_decision, _label_quality_decision, _preprocessing_quality_decision
from uq.contracts.model_layer import ModelContractLoader, research_contract_identities
from uq.errors import ContractError
from uq.models.dataset_writer import DatasetWriter
from uq.models.lightgbm_selection import select_lightgbm_candidate
from uq.models.lightgbm_selection_store import LightGBMSelectionStore
from uq.research_chain.resolver import ResearchChainRequestResolver, ResearchResolutionError, stage_plan_for_request


def _rebind(request: dict) -> dict:
    for field, schema in (
        ("dataset_policy_template", "dataset_policy_template"),
        ("model_definition_template", "model_definition_template"),
    ):
        template = request[field]
        template["template_generation_id"] = template["template_manifest_digest_sha256"] = "0" * 64
        template["template_generation_id"], template["template_manifest_digest_sha256"] = (
            research_contract_identities(template, schema_name=schema)
        )
    request["request_content_generation_id"] = request["manifest_digest_sha256"] = "0" * 64
    request["request_content_generation_id"], request["manifest_digest_sha256"] = (
        research_contract_identities(request, schema_name="research_run_request_v10")
    )
    return request


def _request_for_selection(store: LightGBMSelectionStore) -> dict:
    manifest = _manifest()
    reservation = store.read(manifest["generation_id"])[0]
    credential = store.read_credential(manifest["generation_id"])[0]
    request = _v9_request()
    request["contract_version"] = 10
    request["schema_version"] = "10.0.0"
    request["window_start_date"] = "2026-01-05"
    request["window_end_date"] = "2026-02-16"
    request["dataset_policy_template"]["split_policy"] = deepcopy(manifest["split_policy"])
    model = request["model_definition_template"]
    model["hyperparameters"] = deepcopy(reservation["candidates"][0])
    model["selection_rule"] = "mean_daily_cross_sectional_rank_ic"
    paper = request["paper_execution_template"]
    paper["paper_window_start_date"] = "2026-02-09"
    paper["paper_window_end_date"] = "2026-02-16"
    for field in ("market_data_binding", "calendar_binding", "suspension_binding"):
        paper[field]["window_start"] = "2026-02-09"
        paper[field]["window_end"] = "2026-02-16"
    request["selection_credential_binding"] = {
        "family": "lightgbm_selection_credential",
        "dataset_generation_id": manifest["generation_id"],
        "result_generation_id": credential["result_generation_id"],
        "generation_id": credential["generation_id"],
    }
    return _rebind(request)


def test_v10_request_requires_and_verifies_signed_selection_before_input_resolution(tmp_path):
    store, reservation = _passed_store(tmp_path / "selection")
    store.publish_credential(reservation["dataset_generation_id"],
                             _selection_decision(store, reservation["dataset_generation_id"]))
    request = _request_for_selection(store)
    ModelContractLoader.validate("research_run_request_v10", request)
    assert stage_plan_for_request(request) == stage_plan_for_request({"contract_version": 9})
    with pytest.raises(ResearchResolutionError, match="requires a signed LightGBM selection store"):
        ResearchChainRequestResolver({}).resolve(request)
    changed = deepcopy(request)
    changed["model_definition_template"]["hyperparameters"]["n_estimators"] += 1
    _rebind(changed)
    with pytest.raises(ResearchResolutionError, match="signed LightGBM selection preflight failed"):
        ResearchChainRequestResolver({}, selection_store=store).resolve(changed)
    with pytest.raises(ResearchResolutionError) as failure:
        ResearchChainRequestResolver({}, selection_store=store).resolve(request)
    assert "selection" not in failure.value.detail


def test_v10_selection_split_and_credential_mismatch_fail_before_resolution(tmp_path):
    store, reservation = _passed_store(tmp_path / "selection")
    store.publish_credential(reservation["dataset_generation_id"],
                             _selection_decision(store, reservation["dataset_generation_id"]))
    request = _request_for_selection(store)
    changed = deepcopy(request)
    changed["selection_credential_binding"]["generation_id"] = "0" * 64
    _rebind(changed)
    with pytest.raises(ResearchResolutionError, match="signed LightGBM selection preflight failed"):
        ResearchChainRequestResolver({}, selection_store=store).resolve(changed)
    changed = deepcopy(request)
    changed["dataset_policy_template"]["split_policy"]["splits"][0]["end_date"] = "2026-01-15"
    _rebind(changed)
    with pytest.raises(ResearchResolutionError, match="research split differs from signed selection"):
        ResearchChainRequestResolver({}, selection_store=store).resolve(changed)


def test_v10_full_execute_binds_signed_selection_to_published_model(tmp_path):
    pytest.importorskip("qlib")
    from tests.test_research_chain_phase5 import _build_runner
    from tests.test_research_v9_full_execute import _sample_decision
    from uq.contracts.factor_governance import FactorRegistry
    from uq.factors.store import FactorStore
    from uq.research_chain.resolver import FileResearchRunStore

    adapter, plan, sample = _prepare_v9_dataset_inputs(tmp_path, instrument_drift=0.5)
    plan, paper_adapter, risk_source, _ = _prepare_execution_inputs(tmp_path, adapter, plan)
    dataset_result = adapter.run(
        plan,
        runner_identity={"code_fingerprint": "0" * 64,
                         "environment_profile": "locked-test", "lock_digest_sha256": "0" * 64},
        quality_decision=_dataset_quality_decision(),
        preprocessing_quality_decision=_preprocessing_quality_decision()(
            plan.request["feature_preprocessing_binding"]["generation_id"]),
        label_quality_decision=_label_quality_decision()(
            plan.request["label_binding"]["generation_id"]),
        sample_construction_quality_decision=_sample_decision(sample["generation_id"]),
        created_at="2026-01-30T07:00:00+00:00",
    )
    dataset_manifest, dataset_frame = DatasetWriter(tmp_path).read(
        dataset_result.manifest["dataset_name"], dataset_result.manifest["semantic_version"],
        dataset_result.manifest["generation_id"],
    )
    candidates = [{"n_estimators": 4, "num_leaves": 3,
                   "learning_rate": 0.1, "min_child_samples": 1}]
    store = LightGBMSelectionStore(tmp_path / "selection")
    reservation = store.reserve(dataset_manifest, candidates, seed=7, thread_count=1)
    result = select_lightgbm_candidate(
        dataset_manifest=dataset_manifest, dataset_frame=dataset_frame,
        candidates=candidates, seed=7, thread_count=1,
    )
    store.publish(reservation, result)
    credential = store.publish_credential(
        dataset_manifest["generation_id"],
        _selection_decision(store, dataset_manifest["generation_id"]),
    )
    request = plan.request
    request["contract_version"] = 10
    request["schema_version"] = "10.0.0"
    request["model_definition_template"]["selection_rule"] = result.receipt["selection_metric"]
    request["selection_credential_binding"] = {
        "family": "lightgbm_selection_credential",
        "dataset_generation_id": dataset_manifest["generation_id"],
        "result_generation_id": credential["result_generation_id"],
        "generation_id": credential["generation_id"],
    }
    _rebind(request)
    ModelContractLoader.validate("research_run_request_v10", request)
    plan = replace(plan, request_manifest_digest_sha256=request["manifest_digest_sha256"])
    factor_store = FactorStore(tmp_path, FactorRegistry(Path(__file__).resolve().parents[1]))
    factor_manifest = factor_store.read_manifest(request["factor_binding"]["generation_id"])
    runner = _build_runner(tmp_path, adapter, factor_store, FileResearchRunStore(tmp_path))
    runner.paper_adapter = paper_adapter
    runner.selection_store = store
    outcome = runner.execute(
        plan,
        runner_identity={"code_fingerprint": "0" * 64,
                         "environment_profile": "locked-test", "lock_digest_sha256": "0" * 64},
        quality_decisions=_execution_decisions(factor_manifest),
        scores_by_decision_date=None, decision_dates=["2026-01-29"],
        paper_risk_decision_source=risk_source,
        created_at="2026-01-30T07:00:00+00:00",
    )
    assert outcome.result_manifest["final_status"] == "passed"
    assert runner.model_adapter.last_result.run_manifest["model_dataset_generation_id"] == dataset_manifest["generation_id"]
    assert (runner.model_adapter.last_result.run_manifest["model_definition_generation_id"]
            == runner.model_adapter.last_result.definition["generation_id"])
    resumed, completed = runner._resume_from_passed_stages(plan)
    assert "model_training" in completed
    runner._verify_selection_model_lineage(resumed)
    run_generation = runner.model_adapter.last_result.run_manifest["run_content_generation_id"]
    path = tmp_path / "model_runs" / f"{run_generation}.json"
    published = json.loads(path.read_text(encoding="utf-8"))
    published["model_definition_generation_id"] = "0" * 64
    path.write_text(json.dumps(published), encoding="utf-8")
    with pytest.raises(ContractError, match="model_run stable generation mismatch"):
        runner._verify_selection_model_lineage(resumed)
