"""Immutable diagnostic trial budget and result store for LightGBM selection.

One dataset generation gets one frozen candidate set. A reservation is durable
before fitting starts, so an interrupted attempt cannot silently spend the same
validation budget again. This store does not sign or approve a model.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from ..contracts.canonical_v2 import fsync_dir, fsync_tree
from ..contracts.gate_contracts import sha256_json, validate_contract
from ..contracts.model_layer import (
    ModelContractLoader, bind_reviewed_quality_decision, model_manifest_identities,
    validate_quality_decision_owning_report,
)
from ..contracts.paths import reject_symlinks_within
from ..errors import ContractError
from .lightgbm_selection import (
    LightGBMSelectionFailed, LightGBMSelectionResult, receipt_json,
    validate_selection_candidates,
)


_HEX = re.compile(r"[0-9a-f]{64}\Z")
_CREDENTIAL_CHECKS = {
    "reservation_integrity", "candidate_budget", "validation_only_selection", "result_readback",
}


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _identity(document: dict[str, Any], field: str) -> str:
    return sha256_json({key: value for key, value in document.items() if key != field})


class LightGBMSelectionStore:
    """Reserve one validation campaign per dataset, then publish its outcome."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def _family(self) -> Path:
        family = self.root / "lightgbm_selections"
        reject_symlinks_within(self.root, family, label="LightGBM selection store")
        return family

    def _scope(self, dataset_generation: str) -> Path:
        if not isinstance(dataset_generation, str) or not _HEX.fullmatch(dataset_generation):
            raise ContractError("invalid LightGBM selection dataset generation")
        scope = self._family() / f"dataset={dataset_generation}"
        reject_symlinks_within(self.root, scope, label="LightGBM selection store")
        return scope

    def _lock_path(self, dataset_generation: str) -> Path:
        path = self._family() / "locks" / f"{dataset_generation}.lock"
        reject_symlinks_within(self.root, path, label="LightGBM selection lock")
        return path

    def _read_reservation(self, dataset_generation: str) -> dict[str, Any]:
        path = self._scope(dataset_generation) / "reservation.json"
        reject_symlinks_within(self.root, path, label="LightGBM selection reservation")
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ContractError("LightGBM selection reservation is unavailable") from exc
        validate_contract("lightgbm_selection_reservation.v1.json", document)
        if (document["dataset_generation_id"] != dataset_generation
                or document["reservation_id"] != _identity(document, "reservation_id")
                or document["trial_budget"] != len(document["candidates"])
                or validate_selection_candidates(document["candidates"]) != document["candidates"]):
            raise ContractError("LightGBM selection reservation identity mismatch")
        return document

    def reserve(
        self, dataset_manifest: dict[str, Any], candidates: Sequence[Mapping[str, Any]],
        *, seed: int, thread_count: int,
    ) -> dict[str, Any]:
        ModelContractLoader.validate("model_dataset", dataset_manifest)
        expected_generation, expected_digest = model_manifest_identities(
            dataset_manifest, schema_name="model_dataset",
            exclude_fields={"input_feature_schema_manifest_digest_sha256", "logical_fingerprint",
                            "quality_report_checksum_sha256"},
        )
        if (dataset_manifest["generation_id"] != expected_generation
                or dataset_manifest["manifest_digest_sha256"] != expected_digest):
            raise ContractError("LightGBM selection dataset identity mismatch")
        params = validate_selection_candidates(candidates)
        if (type(seed) is not int or seed < 0
                or type(thread_count) is not int or thread_count < 1):
            raise ContractError("LightGBM selection seed/thread_count are invalid")
        periods: dict[str, list[str]] = {}
        for name in ("train", "validation", "test"):
            matches = [item for item in dataset_manifest["split_policy"]["splits"]
                       if item["name"] == name]
            if len(matches) != 1:
                raise ContractError(f"LightGBM selection needs one {name} split")
            periods[name] = [matches[0]["start_date"], matches[0]["end_date"]]
        unsigned: dict[str, Any] = {
            "record_version": 1,
            "kind": "lightgbm_selection_reservation",
            "protocol": "lightgbm-validation-selection-v2",
            "dataset_generation_id": dataset_manifest["generation_id"],
            "dataset_manifest_digest_sha256": dataset_manifest["manifest_digest_sha256"],
            "dataset_data_checksum_sha256": dataset_manifest["data_checksum_sha256"],
            "feature_columns": dataset_manifest["ordered_features"],
            "train_period": periods["train"],
            "validation_period": periods["validation"],
            "test_period": periods["test"],
            "candidates": params,
            "seed": seed,
            "thread_count": thread_count,
            "trial_budget": len(params),
        }
        document = {**unsigned, "reservation_id": sha256_json(unsigned)}
        validate_contract("lightgbm_selection_reservation.v1.json", document)
        family = self._family()
        locks = family / "locks"
        locks.mkdir(parents=True, exist_ok=True)
        lock_path = self._lock_path(document["dataset_generation_id"])
        scope = self._scope(document["dataset_generation_id"])
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if scope.exists():
                existing = self._read_reservation(document["dataset_generation_id"])
                if existing["reservation_id"] == document["reservation_id"]:
                    raise ContractError("LightGBM selection budget is already reserved for this campaign")
                raise ContractError("LightGBM selection dataset budget is already reserved")
            scope.mkdir()
            path = scope / "reservation.json"
            reject_symlinks_within(self.root, path, label="LightGBM selection reservation")
            with path.open("x", encoding="utf-8") as stream:
                stream.write(json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            fsync_dir(scope)
            fsync_dir(family)
        return self._read_reservation(document["dataset_generation_id"])

    @staticmethod
    def _check_receipt(
        reservation: dict[str, Any], receipt: dict[str, Any],
        model: bytes | None, predictions: pd.DataFrame | None,
    ) -> None:
        if not isinstance(receipt, dict):
            raise ContractError("LightGBM selection receipt must be an object")
        for key, expected in (
            ("protocol", reservation["protocol"]),
            ("dataset_generation_id", reservation["dataset_generation_id"]),
            ("dataset_manifest_digest_sha256", reservation["dataset_manifest_digest_sha256"]),
            ("dataset_data_checksum_sha256", reservation["dataset_data_checksum_sha256"]),
            ("feature_columns", reservation["feature_columns"]),
            ("train_period", reservation["train_period"]),
            ("validation_period", reservation["validation_period"]),
            ("test_period", reservation["test_period"]),
            ("trial_budget", reservation["trial_budget"]),
            ("seed", reservation["seed"]),
            ("thread_count", reservation["thread_count"]),
        ):
            if receipt.get(key) != expected:
                raise ContractError(f"LightGBM selection receipt {key} differs from reservation")
        if (receipt.get("label_column") != "label"
                or receipt.get("selection_metric") != "mean_daily_cross_sectional_rank_ic"
                or receipt.get("test_labels_used_for_selection") is not False):
            raise ContractError("LightGBM selection receipt changes the frozen selection rule")
        trials = receipt.get("trials")
        if not isinstance(trials, list) or len(trials) != reservation["trial_budget"]:
            raise ContractError("LightGBM selection receipt omits a reserved candidate")
        for index, (trial, params) in enumerate(zip(trials, reservation["candidates"], strict=True)):
            if (not isinstance(trial, dict) or trial.get("trial_index") != index
                    or trial.get("parameters") != params
                    or trial.get("status") not in {"passed", "failed"}):
                raise ContractError("LightGBM selection receipt changes a reserved candidate")
            if trial["status"] == "passed":
                score = trial.get("validation_mean_daily_rank_ic")
                count = trial.get("validation_cross_section_count")
                if (type(score) not in {int, float} or not np.isfinite(score)
                        or type(count) is not int or count < 1 or trial.get("failure") is not None):
                    raise ContractError("LightGBM selection passed trial has invalid score")
            else:
                failure = trial.get("failure")
                if (not isinstance(failure, dict)
                        or not isinstance(failure.get("type"), str)
                        or not failure["type"]
                        or not isinstance(failure.get("reason"), str)):
                    raise ContractError("LightGBM selection failed trial lacks a reason")
        status = receipt.get("status")
        if status == "passed":
            index = receipt.get("selected_trial_index")
            if (type(index) is not int or not 0 <= index < len(trials)
                    or trials[index]["status"] != "passed"
                    or receipt.get("selected_parameters") != reservation["candidates"][index]):
                raise ContractError("LightGBM selection receipt has an invalid winner")
            expected_winner = max(
                (trial for trial in trials if trial["status"] == "passed"),
                key=lambda trial: (trial["validation_mean_daily_rank_ic"], -trial["trial_index"]),
            )["trial_index"]
            if index != expected_winner:
                raise ContractError("LightGBM selection winner differs from validation scores")
            if not isinstance(model, bytes) or not model:
                raise ContractError("LightGBM selection model is missing")
            if _sha256(model) != receipt.get("model_sha256"):
                raise ContractError("LightGBM selection model checksum mismatch")
            if (not isinstance(predictions, pd.DataFrame) or predictions.empty
                    or predictions.columns.tolist() != ["instrument", "datetime", "score"]
                    or not np.isfinite(predictions["score"].to_numpy(dtype=float)).all()
                    or len(predictions) != receipt.get("test_prediction_rows")):
                raise ContractError("LightGBM selection predictions are invalid")
            prediction_hash = _sha256(
                predictions.to_csv(index=False, float_format="%.17g").encode("utf-8")
            )
            if prediction_hash != receipt.get("test_prediction_sha256"):
                raise ContractError("LightGBM selection prediction checksum mismatch")
        elif status == "failed":
            if (model is not None or predictions is not None
                    or receipt.get("model_sha256") is not None
                    or receipt.get("test_prediction_rows") is not None
                    or receipt.get("test_prediction_sha256") is not None):
                raise ContractError("failed LightGBM selection cannot publish model artifacts")
            if (any(trial["status"] == "passed" for trial in trials)
                    and not isinstance(receipt.get("refit_failure"), dict)):
                raise ContractError("failed LightGBM selection lacks a refit failure")
        else:
            raise ContractError("LightGBM selection receipt has a nonterminal status")

    def _read_result_dir(
        self, reservation: dict[str, Any], directory: Path,
    ) -> tuple[dict[str, Any], dict[str, Any], bytes | None, pd.DataFrame | None]:
        reject_symlinks_within(self.root, directory, label="LightGBM selection result")
        manifest_path = directory / "manifest.json"
        receipt_path = directory / "receipt.json"
        reject_symlinks_within(self.root, manifest_path, label="LightGBM selection result")
        reject_symlinks_within(self.root, receipt_path, label="LightGBM selection result")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            receipt_bytes = receipt_path.read_bytes()
            receipt = json.loads(receipt_bytes)
        except (OSError, UnicodeError, ValueError) as exc:
            raise ContractError("LightGBM selection result is unreadable") from exc
        validate_contract("lightgbm_selection_result.v1.json", manifest)
        expected_files = {"manifest.json", "receipt.json"}
        if manifest["status"] == "passed":
            expected_files |= {"model.txt", "predictions.parquet"}
        try:
            present_files = {item.name for item in directory.iterdir()}
        except OSError as exc:
            raise ContractError("LightGBM selection result inventory is unreadable") from exc
        if present_files != expected_files:
            raise ContractError("LightGBM selection result file inventory mismatch")
        if (manifest["reservation_id"] != reservation["reservation_id"]
                or manifest["generation_id"] != _identity(manifest, "generation_id")
                or manifest["receipt_checksum_sha256"] != _sha256(receipt_bytes)):
            raise ContractError("LightGBM selection result manifest identity mismatch")
        model: bytes | None = None
        predictions: pd.DataFrame | None = None
        model_path = directory / "model.txt"
        prediction_path = directory / "predictions.parquet"
        reject_symlinks_within(self.root, model_path, label="LightGBM selection result")
        reject_symlinks_within(self.root, prediction_path, label="LightGBM selection result")
        if manifest["status"] == "passed":
            try:
                model = model_path.read_bytes()
                prediction_bytes = prediction_path.read_bytes()
                predictions = pd.read_parquet(io.BytesIO(prediction_bytes))
            except Exception as exc:
                raise ContractError("LightGBM selection result artifacts are unreadable") from exc
            if (_sha256(model) != manifest["model_checksum_sha256"]
                    or _sha256(prediction_bytes) != manifest["prediction_checksum_sha256"]):
                raise ContractError("LightGBM selection result artifact checksum mismatch")
        elif (manifest["model_checksum_sha256"] is not None
              or manifest["prediction_checksum_sha256"] is not None
              or model_path.exists() or prediction_path.exists()):
            raise ContractError("failed LightGBM selection result contains artifacts")
        if not isinstance(receipt, dict):
            raise ContractError("LightGBM selection receipt must be an object")
        if manifest["status"] != receipt.get("status"):
            raise ContractError("LightGBM selection result status differs from receipt")
        self._check_receipt(reservation, receipt, model, predictions)
        return manifest, receipt, model, predictions

    def publish(
        self, reservation: dict[str, Any],
        outcome: LightGBMSelectionResult | LightGBMSelectionFailed,
    ) -> dict[str, Any]:
        dataset_generation = reservation.get("dataset_generation_id")
        if not isinstance(dataset_generation, str):
            raise ContractError("LightGBM selection reservation lacks a dataset generation")
        if isinstance(outcome, LightGBMSelectionResult):
            receipt = outcome.receipt
            model = outcome.model_text
            predictions = outcome.test_predictions
        elif isinstance(outcome, LightGBMSelectionFailed):
            receipt = outcome.receipt
            model = None
            predictions = None
        else:
            raise ContractError("LightGBM selection outcome is invalid")
        scope = self._scope(dataset_generation)
        lock_path = self._lock_path(dataset_generation)
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            published_reservation = self._read_reservation(dataset_generation)
            if reservation != published_reservation:
                raise ContractError("LightGBM selection reservation changed before publication")
            self._check_receipt(reservation, receipt, model, predictions)
            receipt_bytes = receipt_json(receipt).encode("utf-8")
            prediction_bytes: bytes | None = None
            if predictions is not None:
                buffer = io.BytesIO()
                try:
                    predictions.to_parquet(buffer, index=False)
                except Exception as exc:
                    raise ContractError("LightGBM selection predictions cannot be serialized") from exc
                prediction_bytes = buffer.getvalue()
            unsigned = {
                "record_version": 1,
                "kind": "lightgbm_selection_result",
                "reservation_id": reservation["reservation_id"],
                "status": receipt["status"],
                "receipt_checksum_sha256": _sha256(receipt_bytes),
                "model_checksum_sha256": _sha256(model) if model is not None else None,
                "prediction_checksum_sha256": _sha256(prediction_bytes) if prediction_bytes is not None else None,
            }
            manifest = {**unsigned, "generation_id": sha256_json(unsigned)}
            validate_contract("lightgbm_selection_result.v1.json", manifest)
            directory = scope / "result"
            reject_symlinks_within(self.root, directory, label="LightGBM selection result")
            if directory.exists():
                existing = self._read_result_dir(reservation, directory)[0]
                if existing != manifest:
                    raise ContractError("immutable LightGBM selection result has conflicting content")
                return existing
            staging = scope / f".staging_{uuid.uuid4().hex}"
            reject_symlinks_within(self.root, staging, label="LightGBM selection staging")
            staging.mkdir()
            try:
                (staging / "receipt.json").write_bytes(receipt_bytes)
                if model is not None and prediction_bytes is not None:
                    (staging / "model.txt").write_bytes(model)
                    (staging / "predictions.parquet").write_bytes(prediction_bytes)
                (staging / "manifest.json").write_text(
                    json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                fsync_tree(staging)
                verified = self._read_result_dir(reservation, staging)[0]
                if verified != manifest:
                    raise ContractError("staged LightGBM selection result changed")
                staging.replace(directory)
                fsync_dir(scope)
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
                raise
        return self.read(dataset_generation)[1]

    def read(
        self, dataset_generation: str,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], bytes | None, pd.DataFrame | None]:
        reservation = self._read_reservation(dataset_generation)
        directory = self._scope(dataset_generation) / "result"
        reject_symlinks_within(self.root, directory, label="LightGBM selection result")
        if not directory.is_dir():
            raise ContractError("LightGBM selection budget is reserved but has no result")
        manifest, receipt, model, predictions = self._read_result_dir(reservation, directory)
        return reservation, manifest, receipt, model, predictions

    def _read_credential_dir(
        self, directory: Path, reservation: dict[str, Any], result: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        reject_symlinks_within(self.root, directory, label="LightGBM selection credential")
        manifest_path = directory / "manifest.json"
        report_path = directory / "quality_report.json"
        reject_symlinks_within(self.root, manifest_path, label="LightGBM selection credential")
        reject_symlinks_within(self.root, report_path, label="LightGBM selection credential")
        try:
            if {item.name for item in directory.iterdir()} != {"manifest.json", "quality_report.json"}:
                raise ContractError("LightGBM selection credential file inventory mismatch")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ContractError("LightGBM selection credential is unreadable") from exc
        validate_contract("lightgbm_selection_credential.v1.json", manifest)
        if not isinstance(report, dict):
            raise ContractError("LightGBM selection credential report must be an object")
        report_checksum = validate_quality_decision_owning_report(report)
        result_digest = sha256_json(result)
        if (manifest["generation_id"] != _identity(manifest, "generation_id")
                or manifest["dataset_generation_id"] != reservation["dataset_generation_id"]
                or manifest["reservation_id"] != reservation["reservation_id"]
                or manifest["result_generation_id"] != result["generation_id"]
                or manifest["result_manifest_sha256"] != result_digest
                or manifest["review_checksum_sha256"] != report_checksum):
            raise ContractError("LightGBM selection credential identity mismatch")
        if (result["status"] != "passed"
                or report.get("binding_type") != "lightgbm_selection_v1"
                or report.get("bound_generation_id") != result["generation_id"]
                or report.get("subject_content_sha256") != result_digest
                or report.get("status") != "passed"):
            raise ContractError("LightGBM selection credential subject mismatch")
        checks = report.get("checks", [])
        if (len(checks) != len(_CREDENTIAL_CHECKS)
                or {check["name"] for check in checks} != _CREDENTIAL_CHECKS
                or any(check["result"] != "passed" for check in checks)):
            raise ContractError("LightGBM selection credential lacks required passed checks")
        return manifest, report

    def publish_credential(
        self, dataset_generation: str, external_decision: dict[str, Any],
    ) -> dict[str, Any]:
        """Bind an externally signed review to the immutable passed result."""
        scope = self._scope(dataset_generation)
        lock_path = self._lock_path(dataset_generation)
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            reservation, result, _, _, _ = self.read(dataset_generation)
            if result["status"] != "passed":
                raise ContractError("failed LightGBM selection cannot receive a credential")
            result_digest = sha256_json(result)
            report, report_checksum = bind_reviewed_quality_decision(
                external_decision,
                binding_type="lightgbm_selection_v1",
                subject_generation_id=result["generation_id"],
                subject_content_sha256=result_digest,
            )
            unsigned = {
                "record_version": 1,
                "kind": "lightgbm_selection_credential",
                "dataset_generation_id": dataset_generation,
                "reservation_id": reservation["reservation_id"],
                "result_generation_id": result["generation_id"],
                "result_manifest_sha256": result_digest,
                "review_checksum_sha256": report_checksum,
            }
            manifest = {**unsigned, "generation_id": sha256_json(unsigned)}
            validate_contract("lightgbm_selection_credential.v1.json", manifest)
            directory = scope / "credential"
            reject_symlinks_within(self.root, directory, label="LightGBM selection credential")
            if directory.exists():
                existing, _ = self._read_credential_dir(directory, reservation, result)
                if existing != manifest:
                    raise ContractError("immutable LightGBM selection credential has conflicting content")
                return existing
            staging = scope / f".credential_staging_{uuid.uuid4().hex}"
            reject_symlinks_within(self.root, staging, label="LightGBM selection credential staging")
            staging.mkdir()
            try:
                (staging / "manifest.json").write_text(
                    json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                (staging / "quality_report.json").write_text(
                    json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                fsync_tree(staging)
                staged, _ = self._read_credential_dir(staging, reservation, result)
                if staged != manifest:
                    raise ContractError("staged LightGBM selection credential changed")
                staging.replace(directory)
                fsync_dir(scope)
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
                raise
        return self.read_credential(dataset_generation)[0]

    def read_credential(self, dataset_generation: str) -> tuple[dict[str, Any], dict[str, Any]]:
        reservation, result, _, _, _ = self.read(dataset_generation)
        directory = self._scope(dataset_generation) / "credential"
        reject_symlinks_within(self.root, directory, label="LightGBM selection credential")
        if not directory.is_dir():
            raise ContractError("LightGBM selection has no signed credential")
        return self._read_credential_dir(directory, reservation, result)

    def verify_for_training(
        self, *, dataset_manifest: dict[str, Any], definition: dict[str, Any],
        credential_generation_id: str, environment_seed: int, environment_threads: int,
    ) -> dict[str, Any]:
        """Resolve a signed selection against the exact dataset and model definition.

        The caller must obtain the dataset through its owning reader. This check
        runs before model fitting; a future research request can bind its returned
        credential and result generations into the model-run lineage.
        """
        ModelContractLoader.validate("model_dataset", dataset_manifest)
        ModelContractLoader.validate("model_definition", definition)
        generation = dataset_manifest["generation_id"]
        reservation, result, receipt, _, _ = self.read(generation)
        credential, _ = self.read_credential(generation)
        if credential["generation_id"] != credential_generation_id:
            raise ContractError("LightGBM selection credential generation mismatch")
        if (reservation["dataset_manifest_digest_sha256"] != dataset_manifest["manifest_digest_sha256"]
                or reservation["dataset_data_checksum_sha256"] != dataset_manifest["data_checksum_sha256"]
                or reservation["feature_columns"] != dataset_manifest["ordered_features"]):
            raise ContractError("LightGBM selection dataset binding mismatch")
        for name in ("train", "validation", "test"):
            matches = [item for item in dataset_manifest["split_policy"]["splits"]
                       if item["name"] == name]
            if len(matches) != 1 or reservation[f"{name}_period"] != [
                matches[0]["start_date"], matches[0]["end_date"]
            ]:
                raise ContractError("LightGBM selection split binding mismatch")
        if (definition["contract_version"] != 2
                or definition["algorithm"] != "qlib_lightgbm"
                or definition["hyperparameters"] != receipt["selected_parameters"]
                or definition["selection_rule"] != receipt["selection_metric"]):
            raise ContractError("LightGBM model definition differs from signed selection")
        if (definition["seed_policy"] != {"base_seed": reservation["seed"], "derivation": "fixed"}
                or type(environment_seed) is not int or environment_seed != reservation["seed"]
                or type(environment_threads) is not int
                or environment_threads != reservation["thread_count"]
                or environment_threads != 1):
            raise ContractError("LightGBM training determinism differs from signed selection")
        return {
            "dataset_generation_id": generation,
            "selection_result_generation_id": result["generation_id"],
            "selection_credential_generation_id": credential["generation_id"],
            "model_definition_generation_id": definition["generation_id"],
        }

    def verify_request_binding(
        self, *, binding: Mapping[str, Any], template: Mapping[str, Any],
        dataset_policy_template: Mapping[str, Any], environment: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Preflight a reviewed request before it publishes any stage result."""
        if binding.get("family") != "lightgbm_selection_credential":
            raise ContractError("research selection binding has the wrong family")
        dataset_generation = binding.get("dataset_generation_id")
        reservation, result, receipt, _, _ = self.read(dataset_generation)
        credential, _ = self.read_credential(dataset_generation)
        if (binding.get("generation_id") != credential["generation_id"]
                or binding.get("result_generation_id") != result["generation_id"]):
            raise ContractError("research selection binding differs from signed credential")
        splits = dataset_policy_template.get("split_policy", {}).get("splits", [])
        for name in ("train", "validation", "test"):
            matches = [item for item in splits if item.get("name") == name]
            if len(matches) != 1 or reservation[f"{name}_period"] != [
                matches[0]["start_date"], matches[0]["end_date"]
            ]:
                raise ContractError("research split differs from signed selection")
        if (template.get("contract_version") != 2
                or template.get("algorithm") != "qlib_lightgbm"
                or template.get("hyperparameters") != receipt["selected_parameters"]
                or template.get("selection_rule") != receipt["selection_metric"]):
            raise ContractError("research model template differs from signed selection")
        if (template.get("seed_policy") != {"base_seed": reservation["seed"], "derivation": "fixed"}
                or environment.get("seed") != reservation["seed"]
                or environment.get("thread_count") != reservation["thread_count"]
                or reservation["thread_count"] != 1):
            raise ContractError("research determinism differs from signed selection")
        return credential
