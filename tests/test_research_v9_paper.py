from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_paper_execution_contracts import _v2_paper
from tests.test_paper_v4_stage_adapter import _stage
from tests.test_paper_execution_research_stage_runner import _plan, _risk_source
from tests.test_research_v8_risk_parity import _build_v8_risk_request
from uq.contracts.model_layer import ModelContractLoader, research_contract_identities
from uq.errors import ContractError
from uq.research_chain import cli
from uq.research_chain.cli import _dry_run, _execute
from uq.execution.stores import (
    ExecutionConfigV2Store, ExecutionResultV2Store, OrderPlanV2Store,
    PaperPortfolioStateV2Store,
)
from uq.execution.v4_stage_adapter import PaperV4StageAdapter
from uq.research_chain.contracts import research_request_schema_name
from uq.research_chain.resolver import (
    FileResearchRunStore, ResearchChainRequestResolver, ResearchResolutionError,
    ResolvedStageBinding, stage_plan_for_request,
)
from uq.research_chain.runner import ResearchChainRunner


def _rebind_v9_request(request: dict) -> dict:
    dataset = request["dataset_policy_template"]
    dataset["template_generation_id"] = dataset["template_manifest_digest_sha256"] = "0" * 64
    dataset["template_generation_id"], dataset["template_manifest_digest_sha256"] = (
        research_contract_identities(dataset, schema_name="dataset_policy_template")
    )
    request["request_content_generation_id"] = "0" * 64
    request["manifest_digest_sha256"] = "0" * 64
    generation, digest = research_contract_identities(
        request, schema_name="research_run_request_v9"
    )
    request["request_content_generation_id"] = generation
    request["manifest_digest_sha256"] = digest
    return request


def _v9_request() -> dict:
    request = deepcopy(_build_v8_risk_request())
    request["contract_version"] = 9
    request["schema_version"] = "9.0.0"
    dataset = request["dataset_policy_template"]
    dataset["split_policy"]["splits"] = [
        {"name": "train", "start_date": "2025-12-01", "end_date": "2025-12-15"},
        {"name": "validation", "start_date": "2025-12-22", "end_date": "2025-12-31"},
        {"name": "test", "start_date": "2026-01-05", "end_date": "2026-01-06"},
    ]
    paper = request["paper_execution_template"]
    config = _v2_paper("execution_config")
    paper["template_version"] = "3.0.0"
    paper["paper_window_start_date"] = "2026-01-05"
    paper["paper_window_end_date"] = "2026-01-07"
    for field in ("market_data_binding", "calendar_binding", "suspension_binding"):
        paper[field]["window_start"] = "2026-01-05"
        paper[field]["window_end"] = "2026-01-07"
    paper["corporate_action_binding"] = config["corporate_action_binding"]
    paper["action_calendar_binding"] = config["action_calendar_binding"]
    paper["execution_facts_binding"] = config["execution_facts_binding"]
    paper["corporate_action_model"] = config["corporate_action_model"]
    return _rebind_v9_request(request)


def test_v9_template_request_and_dry_run_route(tmp_path) -> None:
    request = _v9_request()
    assert research_request_schema_name(request) == "research_run_request_v9"
    ModelContractLoader.validate("paper_execution_template_v3", request["paper_execution_template"])
    ModelContractLoader.validate("research_run_request_v9", request)
    assert stage_plan_for_request(request) == stage_plan_for_request({"contract_version": 8})
    assert _dry_run(request, data_root=tmp_path)["status"] == "dry_run_published"


def test_v9_template_rejects_v1_paper_binding() -> None:
    template = _v9_request()["paper_execution_template"]
    template["corporate_action_binding"] = {
        "family": "dividend_event_v1", "window_start": "2026-01-05",
        "window_end": "2026-01-07", "set_digest_sha256": "a" * 64,
        "member_count": 1,
    }
    with pytest.raises(ContractError):
        ModelContractLoader.validate("paper_execution_template_v3", template)


def test_v9_refuses_paper_decisions_inside_training_or_without_test_split() -> None:
    request = _v9_request()
    request["paper_execution_template"]["paper_window_start_date"] = "2025-12-01"
    _rebind_v9_request(request)
    with pytest.raises(ContractError, match="isolated test split"):
        ModelContractLoader.validate("research_run_request_v9", request)
    request = _v9_request()
    request["dataset_policy_template"]["split_policy"]["splits"][-1]["name"] = "validation"
    _rebind_v9_request(request)
    with pytest.raises(ContractError, match="exactly one test split"):
        ModelContractLoader.validate("research_run_request_v9", request)
    request = _v9_request()
    request["dataset_policy_template"]["split_policy"]["splits"][1]["end_date"] = "2026-01-05"
    _rebind_v9_request(request)
    with pytest.raises(ContractError, match="isolated test split"):
        ModelContractLoader.validate("research_run_request_v9", request)


def test_v9_resolver_reads_paper_window_from_owning_stores(tmp_path) -> None:
    adapter, _, _, days = _stage(tmp_path)
    request = _v9_request()
    template = request["paper_execution_template"]
    template["paper_window_end_date"] = "2026-01-07"
    for field in ("market_data_binding", "calendar_binding", "suspension_binding"):
        template[field] = adapter.template[field]
    for field in ("corporate_action_binding", "action_calendar_binding", "execution_facts_binding"):
        template[field] = adapter.template[field]
    resolver = ResearchChainRequestResolver(
        {}, market_dataset_store=adapter.market.publisher,
        paper_action_root=tmp_path / "actions",
    )
    resolver._verify_v9_paper_bindings(request)
    with pytest.raises(ResearchResolutionError, match="governed test and execution dates"):
        resolver._verify_v9_paper_bindings(request, expected_sessions=(days[0], days[-1]))
    template["corporate_action_binding"] = dict(template["corporate_action_binding"])
    template["corporate_action_binding"]["data_checksum_sha256"] = "0" * 64
    with pytest.raises(ResearchResolutionError):
        resolver._verify_v9_paper_bindings(request)
    template["corporate_action_binding"] = adapter.template["corporate_action_binding"]
    request["dataset_policy_template"]["split_policy"]["splits"][-1]["end_date"] = days[0]
    _rebind_v9_request(request)
    with pytest.raises(ResearchResolutionError, match="governed test sessions"):
        resolver._verify_v9_paper_bindings(request)


def test_v9_static_reviews_must_name_v2_paper_families(tmp_path) -> None:
    with pytest.raises(ContractError, match="explicit execution_config_v2"):
        _execute(
            _v9_request(), decisions_document={"quality_decisions": {
                "execution_config": {"binding_type": "execution_config_v1"},
            }}, scores_document=None, project_root=tmp_path, data_root=tmp_path,
        )


def test_v9_cli_wires_v2_stores_and_all_paper_decision_dates(tmp_path, monkeypatch) -> None:
    adapter, _, _, days = _stage(tmp_path)
    request = _v9_request()
    template = request["paper_execution_template"]
    template["paper_window_end_date"] = days[-1]
    for field in (
        "market_data_binding", "calendar_binding", "suspension_binding",
        "corporate_action_binding", "action_calendar_binding", "execution_facts_binding",
    ):
        template[field] = adapter.template[field]
    review_types = (
        "execution_config_v2", "order_plan_v2", "execution_result_v2",
        "paper_portfolio_state_v2",
    )
    reviews = {name: {"binding_type": name} for name in review_types}
    risk_path = tmp_path / "risk-documents.json"
    risk_path.write_text(json.dumps({"policy": {}, "policy_review": {}}), encoding="utf-8")
    observed: dict = {}

    class Runner:
        factor_adapter = SimpleNamespace(store=object())
        dataset_adapter = SimpleNamespace(
            universe_store=object(), adjusted_price_store=object(), label_store=object(),
            preprocessing_store=object(), factor_exposure_store=object(),
            sample_construction_store=object(),
        )
        backtest_adapter = SimpleNamespace(backtest_config_store=object())

        def execute(self, plan, **kwargs):
            assert plan.request is request
            assert kwargs["decision_dates"] == days[:-1]
            assert kwargs["scores_by_decision_date"] is None
            assert kwargs["paper_risk_decision_source"] is not None
            for family in ("execution_config", "order_plan", "execution_result", "paper_portfolio_state"):
                assert kwargs["quality_decisions"][family] is reviews[f"{family}_v2"]
            observed["executed"] = True
            return SimpleNamespace(
                result_manifest={
                    "result_content_generation_id": "a" * 64,
                    "manifest_digest_sha256": "b" * 64,
                    "final_status": "passed",
                }, result_path=tmp_path / "result.json",
            )

    def build_runner(**kwargs):
        paper = kwargs["paper_adapter"]
        assert isinstance(paper, PaperV4StageAdapter)
        assert paper.market.sessions() == adapter.market.sessions()
        assert isinstance(paper.config_store, ExecutionConfigV2Store)
        assert isinstance(paper.plan_store, OrderPlanV2Store)
        assert isinstance(paper.result_store, ExecutionResultV2Store)
        assert isinstance(paper.state_store, PaperPortfolioStateV2Store)
        observed["adapter"] = paper
        return Runner()

    def resolver(_stores, **kwargs):
        assert kwargs["paper_action_root"] == tmp_path / "actions"
        assert kwargs["market_dataset_store"] is not None
        return SimpleNamespace(resolve=lambda candidate, **_: SimpleNamespace(request=candidate))

    class Telemetry:
        def __init__(self, *_args):
            self.path = tmp_path / "telemetry.json"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(cli, "_governed_trading_days", lambda *_: adapter.market.sessions())
    monkeypatch.setattr(cli, "_build_runner", build_runner)
    monkeypatch.setattr(cli, "ResearchChainRequestResolver", resolver)
    monkeypatch.setattr(cli, "capture_environment", lambda *_: {})
    monkeypatch.setattr(cli, "verified_runner_identity", lambda *_: {"code_fingerprint": "c" * 64})
    monkeypatch.setattr(cli, "RunTelemetry", Telemetry)
    result = _execute(
        request, decisions_document={"quality_decisions": reviews},
        scores_document=None, project_root=Path(__file__).resolve().parents[1],
        data_root=tmp_path / "actions", membership_root=tmp_path / "membership",
        market_dataset_root=tmp_path / "market", paper_risk_documents_path=risk_path,
    )
    assert observed["executed"] is True
    assert result["status"] == "published"


def test_v9_runner_publishes_and_reconciles_v2_paper_bindings(tmp_path) -> None:
    adapter, portfolio, reviews, days = _stage(tmp_path)
    run_root = tmp_path / "runs"
    run_root.mkdir()
    runner = object.__new__(ResearchChainRunner)
    runner.paper_adapter = adapter
    runner.portfolio_adapter = SimpleNamespace(last_result=portfolio)
    runner.dataset_adapter = SimpleNamespace(
        universe_store=SimpleNamespace(read_manifest=lambda _generation: {"generation_id": "1" * 64})
    )
    runner.run_store = FileResearchRunStore(run_root)
    base = _plan()
    plan = replace(
        base, request={**base.request, "contract_version": 9},
        stage_bindings=(ResolvedStageBinding(
            stage="dataset_preparation", output_family="universe_snapshot",
            generation_id="1" * 64, manifest_digest_sha256="2" * 64,
            data_checksum_sha256="3" * 64,
        ),),
    )
    result = runner._run_paper(
        plan, runner_identity={
            "code_fingerprint": "e" * 64,
            "environment_profile": "locked-test",
            "lock_digest_sha256": "f" * 64,
        }, quality_decisions=reviews, created_at="2026-01-01T00:00:00+00:00",
        risk_decision_source=_risk_source(),
    )
    bindings = [ResolvedStageBinding(
        stage="paper_execution", output_family=item["output_family"],
        generation_id=item["generation_id"],
        manifest_digest_sha256=item["manifest_digest_sha256"],
        data_checksum_sha256=item["data_checksum_sha256"],
        physical_path=item["physical_path"],
        quality_decision_checksum_sha256=item["quality_decision_checksum_sha256"],
    ) for item in result.bindings]
    runner._reconcile_paper_bindings(bindings)
    for binding in bindings:
        runner._readback(binding)
    # A resumed runner has no in-memory stage result and must recover dates
    # and lineage from the published v2 configs and binding paths.
    adapter.last_result = None
    runner._reconcile_paper_bindings(bindings)
    assert result.decision_dates == days[:-1]
