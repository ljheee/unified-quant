from __future__ import annotations

import importlib.util
import hashlib
import json
import sys
from pathlib import Path

import pandas as pd
import pytest

from uq.errors import ContractError
from uq.models.lightgbm_selection import LightGBMSelectionFailed, LightGBMSelectionResult


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/select_lightgbm_candidate.py"
SPEC = importlib.util.spec_from_file_location("select_lightgbm_candidate_cli", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_failed_selection_writes_attempt_receipt_without_a_model(tmp_path, monkeypatch) -> None:
    class FakeDatasetWriter:
        def __init__(self, root):
            self.root = root

        def read(self, name, version, generation):
            return {"generation_id": generation}, object()

    receipt = {"protocol": "lightgbm-validation-selection-v2", "status": "failed",
               "trials": [{"trial_index": 0, "status": "failed"}]}

    def fail(**kwargs):
        raise LightGBMSelectionFailed(receipt)

    monkeypatch.setattr(MODULE, "DatasetWriter", FakeDatasetWriter)
    monkeypatch.setattr(MODULE, "select_lightgbm_candidate", fail)
    output = tmp_path / "selection"
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--dataset-store", str(tmp_path / "dataset"),
        "--dataset-name", "fixture", "--dataset-version", "1.0.0",
        "--generation-id", "a" * 64, "--output-dir", str(output),
    ])
    with pytest.raises(LightGBMSelectionFailed):
        MODULE.main()
    assert json.loads((output / "selection-receipt.json").read_text()) == receipt
    assert not (output / "model.txt").exists()
    assert not (output / "test-predictions.parquet").exists()
    with pytest.raises(ContractError, match="must be new"):
        MODULE.main()
    assert json.loads((output / "selection-receipt.json").read_text()) == receipt


@pytest.mark.parametrize("tamper_prediction", [False, True])
def test_passed_receipt_is_written_only_after_artifact_readback(tmp_path, monkeypatch,
                                                               tamper_prediction) -> None:
    class FakeDatasetWriter:
        def __init__(self, root):
            self.root = root

        def read(self, name, version, generation):
            return {"generation_id": generation}, object()

    predictions = pd.DataFrame({
        "instrument": ["600000.XSHG"],
        "datetime": [pd.Timestamp("2026-02-09")],
        "score": [0.25],
    })
    model = b"fixture-model"
    receipt = {
        "protocol": "lightgbm-validation-selection-v2", "status": "passed",
        "model_sha256": hashlib.sha256(model).hexdigest(),
        "test_prediction_rows": 1,
        "test_prediction_sha256": hashlib.sha256(
            predictions.to_csv(index=False, float_format="%.17g").encode("utf-8")
        ).hexdigest(),
    }
    monkeypatch.setattr(MODULE, "DatasetWriter", FakeDatasetWriter)
    monkeypatch.setattr(MODULE, "select_lightgbm_candidate", lambda **kwargs:
                        LightGBMSelectionResult(receipt, model, predictions))
    if tamper_prediction:
        original_read = MODULE.pd.read_parquet

        def corrupted_read(path):
            result = original_read(path)
            result.loc[0, "score"] = 0.5
            return result

        monkeypatch.setattr(MODULE.pd, "read_parquet", corrupted_read)
    output = tmp_path / "selection"
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--dataset-store", str(tmp_path / "dataset"),
        "--dataset-name", "fixture", "--dataset-version", "1.0.0",
        "--generation-id", "a" * 64, "--output-dir", str(output),
    ])
    if tamper_prediction:
        with pytest.raises(ContractError, match="prediction readback mismatch"):
            MODULE.main()
        assert not (output / "selection-receipt.json").exists()
    else:
        assert MODULE.main() == 0
        assert json.loads((output / "selection-receipt.json").read_text()) == receipt
        assert (output / "model.txt").read_bytes() == model
