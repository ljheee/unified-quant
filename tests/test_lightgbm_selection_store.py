from __future__ import annotations

import importlib.util
import hashlib
import json
from pathlib import Path

import pytest

from tests.test_lightgbm_selection import _frame, _manifest
from uq.errors import ContractError
from uq.contracts.gate_contracts import sha256_json
from uq.contracts.model_layer import create_reviewed_quality_decision
from uq.models.lightgbm_selection import LightGBMSelectionFailed, select_lightgbm_candidate
from uq.models.lightgbm_selection_store import LightGBMSelectionStore
from uq.models.definition import ModelDefinitionBuilder
from tests.review_key import REVIEWER_PRIVATE_KEY


CANDIDATES = [{"n_estimators": 8, "num_leaves": 5,
               "learning_rate": 0.1, "min_child_samples": 5}]
SCRIPT = Path(__file__).resolve().parents[1] / "scripts/run_lightgbm_selection_budget.py"
SPEC = importlib.util.spec_from_file_location("run_lightgbm_selection_budget", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
CREDENTIAL_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/publish_lightgbm_selection_credential.py"
CREDENTIAL_SPEC = importlib.util.spec_from_file_location(
    "publish_lightgbm_selection_credential", CREDENTIAL_SCRIPT,
)
CREDENTIAL_MODULE = importlib.util.module_from_spec(CREDENTIAL_SPEC)
CREDENTIAL_SPEC.loader.exec_module(CREDENTIAL_MODULE)


def _passed_store(tmp_path: Path) -> tuple[LightGBMSelectionStore, dict]:
    pytest.importorskip("lightgbm")
    store = LightGBMSelectionStore(tmp_path)
    reservation = store.reserve(_manifest(), CANDIDATES, seed=7, thread_count=1)
    outcome = select_lightgbm_candidate(
        dataset_manifest=_manifest(), dataset_frame=_frame(), candidates=CANDIDATES,
    )
    store.publish(reservation, outcome)
    return store, reservation


def _selection_decision(store: LightGBMSelectionStore, dataset_generation: str) -> dict:
    result = store.read(dataset_generation)[1]
    return create_reviewed_quality_decision(
        binding_type="lightgbm_selection_v1", policy="reject_all", status="passed",
        checks=[{"name": name, "threshold": True, "observed": True,
                 "level": "error", "result": "passed"} for name in (
                     "reservation_integrity", "candidate_budget",
                     "validation_only_selection", "result_readback",
                 )],
        errors=[], warnings=[], producer_code_fingerprint="0" * 64,
        private_key_pem=REVIEWER_PRIVATE_KEY,
        subject_generation_id=result["generation_id"],
        subject_content_sha256=sha256_json(result),
    )


def _model_definition(parameters: dict | None = None, *, seed: int = 7) -> dict:
    return ModelDefinitionBuilder(
        run_content_generation_id="0" * 64, reviewed=True, code_fingerprint="a" * 64,
    ).build(
        model_set="lightgbm_selection_fixture", model_version="1.0.0",
        algorithm="qlib_lightgbm", hyperparameters=parameters or CANDIDATES[0],
        seed_policy={"base_seed": seed, "derivation": "fixed"},
        feature_schema_generation_id="b" * 64,
        compatible_dataset_versions=["1.0.0"],
        metrics=[{"name": "rank_ic", "direction": "maximize"}],
        selection_rule="mean_daily_cross_sectional_rank_ic", contract_version=2,
    )


def test_reservation_freezes_the_dataset_budget_before_any_training(tmp_path) -> None:
    store = LightGBMSelectionStore(tmp_path)
    reservation = store.reserve(_manifest(), CANDIDATES, seed=7, thread_count=1)
    assert reservation["trial_budget"] == 1
    assert reservation["feature_columns"] == ["signal", "noise"]
    assert reservation["test_period"] == ["2026-02-09", "2026-02-13"]
    with pytest.raises(ContractError, match="already reserved"):
        LightGBMSelectionStore(tmp_path).reserve(_manifest(), CANDIDATES, seed=7, thread_count=1)
    with pytest.raises(ContractError, match="dataset budget is already reserved"):
        store.reserve(_manifest(), [{**CANDIDATES[0], "n_estimators": 10}],
                      seed=7, thread_count=1)
    with pytest.raises(ContractError, match="reserved but has no result"):
        store.read(_manifest()["generation_id"])


def test_passed_result_is_immutable_and_read_back_through_store(tmp_path) -> None:
    store, reservation = _passed_store(tmp_path)
    frozen, manifest, receipt, model, predictions = store.read(_manifest()["generation_id"])
    assert frozen == reservation
    assert manifest["status"] == receipt["status"] == "passed"
    assert model is not None and predictions is not None
    assert len(predictions) == receipt["test_prediction_rows"]
    with pytest.raises(ContractError, match="already reserved"):
        store.reserve(_manifest(), CANDIDATES, seed=7, thread_count=1)


def test_store_rejects_tampered_artifact_and_reservation(tmp_path) -> None:
    store, reservation = _passed_store(tmp_path)
    scope = tmp_path / "lightgbm_selections" / f"dataset={reservation['dataset_generation_id']}"
    model_path = scope / "result" / "model.txt"
    model_path.write_bytes(model_path.read_bytes() + b"tampered")
    with pytest.raises(ContractError, match="artifact checksum mismatch"):
        store.read(reservation["dataset_generation_id"])
    document = json.loads((scope / "reservation.json").read_text())
    document["seed"] = 99
    (scope / "reservation.json").write_text(json.dumps(document))
    with pytest.raises(ContractError, match="reservation identity mismatch"):
        store.read(reservation["dataset_generation_id"])


def test_store_rejects_receipt_shape_and_unexpected_result_file(tmp_path) -> None:
    store, reservation = _passed_store(tmp_path)
    result = (tmp_path / "lightgbm_selections"
              / f"dataset={reservation['dataset_generation_id']}" / "result")
    extra = result / "unexpected.txt"
    extra.write_text("unexpected", encoding="utf-8")
    with pytest.raises(ContractError, match="file inventory mismatch"):
        store.read(reservation["dataset_generation_id"])
    extra.unlink()
    receipt_bytes = b"[]"
    (result / "receipt.json").write_bytes(receipt_bytes)
    manifest_path = result / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["receipt_checksum_sha256"] = hashlib.sha256(receipt_bytes).hexdigest()
    manifest["generation_id"] = sha256_json({key: value for key, value in manifest.items()
                                               if key != "generation_id"})
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ContractError, match="receipt must be an object"):
        store.read(reservation["dataset_generation_id"])


def test_store_accepts_symlink_spelled_root_but_rejects_link_inside_result(tmp_path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "spelled-link"
    link.symlink_to(real, target_is_directory=True)
    store, reservation = _passed_store(link)
    assert store.read(reservation["dataset_generation_id"])[1]["status"] == "passed"
    model_path = (link / "lightgbm_selections"
                  / f"dataset={reservation['dataset_generation_id']}" / "result" / "model.txt")
    external = tmp_path / "external-model.txt"
    external.write_bytes(model_path.read_bytes())
    model_path.unlink()
    model_path.symlink_to(external)
    with pytest.raises(ContractError, match="symbolic links are forbidden"):
        store.read(reservation["dataset_generation_id"])


def test_failed_selection_is_published_without_artifacts_and_still_consumes_budget(
    tmp_path, monkeypatch,
) -> None:
    lightgbm = pytest.importorskip("lightgbm")

    def broken_regressor(**kwargs):
        raise ValueError("synthetic fit refusal")

    monkeypatch.setattr(lightgbm, "LGBMRegressor", broken_regressor)
    store = LightGBMSelectionStore(tmp_path)
    reservation = store.reserve(_manifest(), CANDIDATES, seed=7, thread_count=1)
    with pytest.raises(LightGBMSelectionFailed) as failure:
        select_lightgbm_candidate(
            dataset_manifest=_manifest(), dataset_frame=_frame(), candidates=CANDIDATES,
        )
    manifest = store.publish(reservation, failure.value)
    assert manifest["status"] == "failed"
    _, _, receipt, model, predictions = store.read(reservation["dataset_generation_id"])
    assert receipt["trials"][0]["status"] == "failed"
    assert model is None and predictions is None
    with pytest.raises(ContractError, match="already reserved"):
        store.reserve(_manifest(), CANDIDATES, seed=7, thread_count=1)
    with pytest.raises(ContractError, match="failed LightGBM selection"):
        store.publish_credential(reservation["dataset_generation_id"], {})


def test_signed_credential_is_bound_to_read_back_result_and_immutable(tmp_path) -> None:
    store, reservation = _passed_store(tmp_path)
    generation = reservation["dataset_generation_id"]
    decision = _selection_decision(store, generation)
    credential = store.publish_credential(generation, decision)
    assert credential["result_generation_id"] == store.read(generation)[1]["generation_id"]
    assert LightGBMSelectionStore(tmp_path).read_credential(generation)[0] == credential
    assert store.publish_credential(generation, decision) == credential
    with pytest.raises(ContractError, match="different subject generation"):
        store.publish_credential(generation, {**decision, "subject_generation_id": "0" * 64})

    path = (tmp_path / "lightgbm_selections" / f"dataset={generation}"
            / "credential" / "quality_report.json")
    report = json.loads(path.read_text(encoding="utf-8"))
    report["checks"][0]["observed"] = False
    path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ContractError, match="checksum mismatch"):
        store.read_credential(generation)


def test_credential_cli_consumes_external_decision_without_signing(tmp_path, capsys) -> None:
    store, reservation = _passed_store(tmp_path)
    generation = reservation["dataset_generation_id"]
    decision_path = tmp_path / "external_decision.json"
    decision_path.write_text(json.dumps(_selection_decision(store, generation)), encoding="utf-8")
    assert CREDENTIAL_MODULE.main([
        "--selection-store", str(tmp_path),
        "--dataset-generation", generation,
        "--external-decision-json", str(decision_path),
    ]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["credential_generation_id"] == store.read_credential(generation)[0]["generation_id"]


def test_credential_read_rejects_internal_symlink(tmp_path) -> None:
    store, reservation = _passed_store(tmp_path)
    generation = reservation["dataset_generation_id"]
    store.publish_credential(generation, _selection_decision(store, generation))
    report_path = (tmp_path / "lightgbm_selections" / f"dataset={generation}"
                   / "credential" / "quality_report.json")
    external = tmp_path / "external_review.json"
    external.write_bytes(report_path.read_bytes())
    report_path.unlink()
    report_path.symlink_to(external)
    with pytest.raises(ContractError, match="symbolic links are forbidden"):
        store.read_credential(generation)


def test_signed_selection_must_match_actual_training_definition(tmp_path) -> None:
    store, reservation = _passed_store(tmp_path)
    generation = reservation["dataset_generation_id"]
    credential = store.publish_credential(generation, _selection_decision(store, generation))
    kwargs = {
        "dataset_manifest": _manifest(),
        "definition": _model_definition(),
        "credential_generation_id": credential["generation_id"],
        "environment_seed": 7,
        "environment_threads": 1,
    }
    binding = store.verify_for_training(**kwargs)
    assert binding["selection_result_generation_id"] == store.read(generation)[1]["generation_id"]
    assert binding["model_definition_generation_id"] == kwargs["definition"]["generation_id"]
    with pytest.raises(ContractError, match="model definition differs"):
        store.verify_for_training(**{**kwargs, "definition": _model_definition({
            **CANDIDATES[0], "n_estimators": 9,
        })})
    different_rule = ModelDefinitionBuilder(
        run_content_generation_id="0" * 64, reviewed=True, code_fingerprint="a" * 64,
    ).build(
        model_set="lightgbm_selection_fixture", model_version="1.0.0",
        algorithm="qlib_lightgbm", hyperparameters=CANDIDATES[0],
        seed_policy={"base_seed": 7, "derivation": "fixed"},
        feature_schema_generation_id="b" * 64,
        compatible_dataset_versions=["1.0.0"],
        metrics=[{"name": "rank_ic", "direction": "maximize"}],
        selection_rule="other_metric", contract_version=2,
    )
    with pytest.raises(ContractError, match="model definition differs"):
        store.verify_for_training(**{**kwargs, "definition": different_rule})
    with pytest.raises(ContractError, match="determinism differs"):
        store.verify_for_training(**{**kwargs, "definition": _model_definition(seed=8)})
    with pytest.raises(ContractError, match="determinism differs"):
        store.verify_for_training(**{**kwargs, "environment_threads": 2})
    with pytest.raises(ContractError, match="credential generation mismatch"):
        store.verify_for_training(**{**kwargs, "credential_generation_id": "0" * 64})


def test_budget_cli_uses_owner_dataset_read_and_publishes_result(tmp_path, monkeypatch, capsys) -> None:
    pytest.importorskip("lightgbm")

    class FakeDatasetWriter:
        def __init__(self, root):
            self.root = root

        def read(self, name, version, generation):
            assert generation == _manifest()["generation_id"]
            return _manifest(), _frame()

    monkeypatch.setattr(MODULE, "DatasetWriter", FakeDatasetWriter)
    candidates = tmp_path / "candidates.json"
    candidates.write_text(json.dumps(CANDIDATES), encoding="utf-8")
    args = ["--dataset-store", str(tmp_path / "dataset"),
            "--dataset-name", "lightgbm_fixture", "--dataset-version", "1.0.0",
            "--generation-id", _manifest()["generation_id"],
            "--selection-store", str(tmp_path / "selections"),
            "--candidates-json", str(candidates)]
    assert MODULE.main(args) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "passed"
    store = LightGBMSelectionStore(tmp_path / "selections")
    assert store.read(_manifest()["generation_id"])[1]["generation_id"] == printed["generation_id"]
    with pytest.raises(ContractError, match="already reserved"):
        MODULE.main(args)
