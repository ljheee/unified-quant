"""Regression tests for scripts/publish_feature_preprocessing.py.

This entry point is the last missing producer for a v5 execute: it turns governed
factor partitions into a reviewed `feature_preprocessing` artifact. The cases that
matter are the ones where a wrong choice would publish something its only consumer
must reject:

* the artifact pins `input_frame_sha256`, so the frame it describes has to be the
  frame the research stage reconstructs -- which under `drop_incomplete_rows` is the
  post-drop frame;
* the entry point must never sign its own review, because a self-attested quality
  decision is not a review;
* a null feature without the drop flag must be refused rather than published.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from uq.contracts.artifacts import QualityReportStore
from uq.contracts.canonical_v2 import file_sha256_bytes
from uq.contracts.factor_governance import FactorRegistry
from uq.contracts.model_layer import (
    ModelQualityReviewRegistry,
    create_reviewed_quality_decision,
)
from uq.errors import ContractError
from uq.factors.engine import FactorEngine
from uq.factors.store import FactorStore, factor_generation
from uq.research_chain.owning_contracts import (
    FactorExposureStore,
    FeaturePreprocessingStore,
    FeatureSchemaStore,
)
from tests.review_key import REVIEWER_PRIVATE_KEY

_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "publish_feature_preprocessing", _ROOT / "scripts" / "publish_feature_preprocessing.py"
)
module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(module)

DATES = pd.bdate_range("2026-01-05", periods=4)
_CUTOFF = datetime.fromisoformat("2026-01-08T15:00:00+08:00")
INSTRUMENTS = ("600000.XSHG", "000001.XSHE", "300750.XSHE")


def _publish_factor(root: Path, frame: pd.DataFrame, partition_date: date) -> dict:
    """Publish one factor partition with a quality report the store will accept.

    The report has to be the one the governed engine would produce for this frame,
    not a hand-written stub: `FactorStore.publish` recomputes the local quality
    verdict and refuses a report that does not agree with it. A null in a factor
    column is legal here (the reviewed check is a null-*rate* threshold), which is
    exactly the production situation this entry point has to handle.
    """
    registry = FactorRegistry(_ROOT)
    engine = FactorEngine(root, registry, run_visible_cutoff=_CUTOFF)
    request = engine.build_request(
        trade_date=partition_date, factor_set="basic", factor_version="2.0.0",
    )
    result = engine.create_result(
        request, frame, input_lineage=({
            "factor_set": "basic", "factor_version": "2.0.0",
            "dataset": "bars_daily", "schema_version": "v2",
            "generation_id": "a" * 64, "data_checksum_sha256": "b" * 64,
        },),
    )
    if result.status != "passed":
        raise AssertionError(f"engine refused the test frame: {result.errors}")
    arguments = {
        "frame": frame,
        "factor_set": "basic",
        "factor_version": "2.0.0",
        "partition_date": partition_date,
        "input_dataset": "bars_daily",
        "input_schema_version": "v2",
        "upstream_generation_id": "a" * 64,
        "upstream_data_checksum": "b" * 64,
        "quality_report_checksum": "",
        "upstream_created_at": datetime.fromisoformat("2026-01-04T15:00:00+08:00"),
    }
    # `factor_generation` otherwise rebuilds a registry from this module's location
    # and resolves `basic/1.0.0`, which produces a manifest the store then refuses on
    # fingerprint grounds. Pass the injected registry so generation and publish agree.
    generation = factor_generation(**arguments, registry=registry)
    local = result.quality_report
    QualityReportStore().save(root, {
        "report_version": 1, "binding_type": "factor_v1",
        "bound_generation_id": generation, "policy": local["policy"],
        "status": local["status"], "checks": local["checks"],
        "errors": local["errors"], "warnings": local["warnings"],
    })
    report_path = root / "reports" / "factor_v1" / generation / "report.json"
    arguments["quality_report_checksum"] = file_sha256_bytes(report_path.read_bytes())
    FactorStore(root, registry).publish(
        **{k: v for k, v in arguments.items() if k != "frame"}, frame=frame
    )
    return json.loads(
        (root / "factors").rglob("manifest.json").__next__().read_text()
    )


def _factor_frame(null_cell: bool = False) -> pd.DataFrame:
    rows = []
    for index, instrument in enumerate(INSTRUMENTS):
        for position, day in enumerate(DATES):
            value = float(index + position)
            if null_cell and instrument == "600000.XSHG" and position == 1:
                value = float("nan")
            rows.append({
                "instrument": instrument, "datetime": day,
                "range_ratio_1d": value, "close_location_1d": value,
                "amount_20d": value, "volume_ratio_20d": value,
            })
    # `logical_fingerprint` is row-order sensitive, and `FactorStore.publish`
    # re-derives it from the frame it reads back (which parquet returns in the
    # written order). Publish a canonically sorted frame so the two agree.
    return pd.DataFrame(rows).sort_values(
        ["instrument", "datetime"], kind="mergesort"
    ).reset_index(drop=True)


def _decision_document(tmp_path: Path, subject_generation_id: str) -> Path:
    """A decision signed by the *external* reviewer role, as a real run would carry."""
    decision = create_reviewed_quality_decision(
        binding_type="feature_preprocessing_v1",
        policy="cross_sectional_stateless_v1",
        status="passed",
        checks=[{"name": "key_reconciliation", "threshold": 0, "observed": 0,
                 "level": "error", "result": "passed"}],
        errors=[], warnings=[], producer_code_fingerprint="0" * 64,
        private_key_pem=REVIEWER_PRIVATE_KEY,
        subject_generation_id=subject_generation_id,
    )
    path = tmp_path / "decisions.json"
    path.write_text(json.dumps({"quality_decisions": {"feature_preprocessing": decision}}))
    return path


def _argv(tmp_path: Path, *, drop: bool, decisions: Path, partition: date) -> list[str]:
    return [
        "--factor-root", str(tmp_path / "factors-root"),
        "--feature-schema-root", str(tmp_path / "governed"),
        "--preprocessing-root", str(tmp_path / "governed"),
        "--factor-set", "basic", "--factor-version", "2.0.0",
        "--preprocess-name", "basic-standardized-v1",
        "--semantic-version", "1.0.0",
        "--transform", "standardize_cross_section",
        "--partition-date", partition.isoformat(),
        "--quality-decisions-json", str(decisions),
        "--out", str(tmp_path / "report.json"),
        *(["--drop-incomplete-rows"] if drop else []),
    ]


def _prepare(
    tmp_path: Path, null_cell: bool = False, frame: pd.DataFrame | None = None,
) -> date:
    root = tmp_path / "factors-root"
    root.mkdir(parents=True, exist_ok=True)
    partition = DATES[0].date()
    _publish_factor(
        root, _factor_frame(null_cell) if frame is None else frame, partition
    )
    return partition


def _expected_generation(tmp_path: Path, drop: bool, null_cell: bool) -> str:
    """The generation the artifact will carry, derived the same way the script does."""
    from uq.models.feature_preprocessing import FeaturePreprocessorBuilder, complete_rows
    from uq.models.features import FeatureSchemaBuilder
    from uq.contracts.model_layer import model_manifest_identities

    frame = _factor_frame(null_cell)
    features = [c for c in frame.columns if c not in ("instrument", "datetime")]
    if drop and null_cell:
        frame = complete_rows(frame, features)
    builder = FeaturePreprocessorBuilder(
        preprocess_name="basic-standardized-v1", semantic_version="1.0.0",
        transform="standardize_cross_section",
    )
    transformed = builder.transform(frame, features)
    input_schema = FeatureSchemaBuilder().build(
        frame, source_factor_set="basic", source_factor_version="2.0.0"
    )
    output_schema = FeatureSchemaBuilder().build(
        transformed, source_factor_set="basic", source_factor_version="2.0.0"
    )
    for column in output_schema["columns"]:
        column["transform_status"] = "standardized"
        column["source_factor"] = column["name"]
    output_schema["generation_id"], output_schema["manifest_digest_sha256"] = (
        model_manifest_identities(output_schema, schema_name="feature_schema")
    )
    manifest = builder.build(
        frame, transformed,
        input_factor_set="basic", input_factor_version="2.0.0",
        input_factor_generation_ids=[
            json.loads((tmp_path / "factors-root" / "factors").rglob("manifest.json").__next__().read_text())["generation_id"]
        ],
        ordered_features=features,
        input_feature_schema=input_schema, output_feature_schema=output_schema,
    )
    return manifest["generation_id"]


def test_publishes_an_artifact_the_governed_store_can_read_back(tmp_path: Path) -> None:
    partition = _prepare(tmp_path)
    decisions = _decision_document(tmp_path, _expected_generation(tmp_path, False, False))
    code = module.main(_argv(tmp_path, drop=False, decisions=decisions, partition=partition))
    assert code == 0
    report = json.loads((tmp_path / "report.json").read_text())
    store = FeaturePreprocessingStore(tmp_path / "governed")
    manifest = store.read_manifest(report["generation_id"])
    assert manifest["generation_id"] == report["generation_id"]
    assert manifest["ordered_features"] == [
        "range_ratio_1d", "close_location_1d", "amount_20d", "volume_ratio_20d"
    ]
    assert report["binding"]["family"] == "feature_preprocessing"


def test_review_candidate_is_readable_and_does_not_publish(tmp_path: Path) -> None:
    partition = _prepare(tmp_path)
    argv = _argv(
        tmp_path, drop=False, decisions=tmp_path / "unused.json", partition=partition
    )
    decision_index = argv.index("--quality-decisions-json")
    argv[decision_index:decision_index + 2] = [
        "--candidate-frame-out", str(tmp_path / "candidate.parquet")
    ]
    assert module.main(argv) == 0
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["review_status"] == "pending_external_quality_decision"
    assert report["preprocessing_manifest"]["generation_id"] == _expected_generation(
        tmp_path, False, False
    )
    frame = pd.read_parquet(tmp_path / "candidate.parquet")
    assert len(frame) == len(_factor_frame())
    assert not (tmp_path / "governed" / "feature_preprocessing").exists()
    assert not (tmp_path / "governed" / "feature_schemas").exists()


def test_neutralization_can_explicitly_drop_rows_without_reviewed_exposure(
    tmp_path: Path,
) -> None:
    extra_rows = []
    for instrument_index, instrument in enumerate(("601000.XSHG", "601001.XSHG")):
        for day_index, day in enumerate(DATES):
            value = float(10 + instrument_index + day_index)
            extra_rows.append({
                "instrument": instrument, "datetime": day,
                "range_ratio_1d": value, "close_location_1d": value,
                "amount_20d": value, "volume_ratio_20d": value,
            })
    source_frame = pd.concat([_factor_frame(), pd.DataFrame(extra_rows)]).sort_values(
        ["instrument", "datetime"], kind="mergesort"
    ).reset_index(drop=True)
    partition = _prepare(tmp_path, frame=source_frame)
    rows = []
    for instrument_index, instrument in enumerate(source_frame["instrument"].unique()):
        for day_index, day in enumerate(DATES):
            if instrument == "600000.XSHG" and day_index == 1:
                continue
            rows.append({
                "instrument": instrument,
                "datetime": day,
                "industry": "sector",
                "market_cap": float((instrument_index + 1) * 1_000_000),
                "liquidity": float((instrument_index + 1) * (day_index + 1)),
                "available_at": f"{day.date().isoformat()}T09:00:00+08:00",
            })
    registry = ModelQualityReviewRegistry().bindings["factor_exposure_panel_v1"]

    def quality_decision(generation_id):
        return create_reviewed_quality_decision(
            binding_type="factor_exposure_panel_v1",
            policy=registry["policy"],
            status="passed",
            checks=[{
                "name": name,
                "threshold": 0,
                "observed": 0,
                "level": "error",
                "result": "passed",
            } for name in registry["allowed_checks"]],
            errors=[],
            warnings=[],
            producer_code_fingerprint="0" * 64,
            private_key_pem=REVIEWER_PRIVATE_KEY,
            subject_generation_id=generation_id,
        )

    exposure = FactorExposureStore(tmp_path / "exposure").publish(
        pd.DataFrame(rows),
        controls=["industry", "market_cap", "liquidity"],
        source_id="test-effective-interval-exposure",
        source_approval_ref="diagnostic-test-only",
        quality_decision=quality_decision,
    )
    argv = _argv(
        tmp_path, drop=False, decisions=tmp_path / "unused.json",
        partition=partition,
    )
    argv[argv.index("--transform") + 1] = "neutralize_factor_panel"
    argv[argv.index("--preprocess-name") + 1] = "basic-three-control-neutralized"
    decision_index = argv.index("--quality-decisions-json")
    argv[decision_index:decision_index + 2] = [
        "--candidate-frame-out", str(tmp_path / "neutralized.parquet")
    ]
    argv.extend([
        "--factor-exposure-root", str(tmp_path / "exposure"),
        "--factor-exposure-generation", exposure["generation_id"],
        "--neutralization-control", "industry",
        "--neutralization-control", "market_cap",
        "--neutralization-control", "liquidity",
    ])
    assert module.main(argv) == 2
    assert not (tmp_path / "neutralized.parquet").exists()
    assert not (tmp_path / "report.json").exists()
    argv.append("--drop-missing-exposure-rows")
    assert module.main(argv) == 0
    frame = pd.read_parquet(tmp_path / "neutralized.parquet")
    assert len(frame) == len(source_frame) - 1
    dropped_row = frame.loc[
        frame["instrument"].eq("600000.XSHG")
        & frame["datetime"].eq(DATES[1])
    ]
    assert dropped_row.empty
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["exposure_coverage"] == {
        "policy": "drop_missing_exposure_rows",
        "factor_rows_before_exposure_alignment": len(source_frame),
        "factor_instruments_before_exposure_alignment": source_frame["instrument"].nunique(),
        "matched_rows": len(source_frame) - 1,
        "matched_instruments": source_frame["instrument"].nunique(),
        "dropped_missing_exposure_rows": 1,
        "dropped_missing_exposure_instruments": 1,
        "fully_dropped_missing_exposure_instruments": 0,
        "source_coverage_complete": False,
    }


def test_the_artifact_never_signs_its_own_review(tmp_path: Path) -> None:
    partition = _prepare(tmp_path)
    decisions = _decision_document(tmp_path, _expected_generation(tmp_path, False, False))
    module.main(_argv(tmp_path, drop=False, decisions=decisions, partition=partition))
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["review"]["signed_by_script"] is False
    assert report["review"]["status"] == "passed"


def test_drop_incomplete_rows_publishes_the_post_drop_frame(tmp_path: Path) -> None:
    # The stage re-checks `input_frame_sha256` against the frame it reconstructs,
    # and under `drop_incomplete_rows` it reconstructs the post-drop frame. An
    # artifact built over the unfiltered frame would be refused at execute time, so
    # the publisher has to drop first -- and say what it dropped.
    partition = _prepare(tmp_path, null_cell=True)
    decisions = _decision_document(tmp_path, _expected_generation(tmp_path, True, True))
    code = module.main(_argv(tmp_path, drop=True, decisions=decisions, partition=partition))
    assert code == 0
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["dropped_incomplete_rows"]["rows"] == 1
    assert report["dropped_incomplete_rows"]["per_feature"] == {
        "range_ratio_1d": 1, "close_location_1d": 1,
        "amount_20d": 1, "volume_ratio_20d": 1,
    }
    assert report["rows"] == len(DATES) * len(INSTRUMENTS) - 1
    assert report["instruments"] == len(INSTRUMENTS)
    # the published artifact really attests the post-drop frame
    store = FeaturePreprocessingStore(tmp_path / "governed")
    manifest = store.read_manifest(report["generation_id"])
    assert manifest["output_frame_row_count"] == len(DATES) * len(INSTRUMENTS) - 1


def test_a_null_feature_without_the_drop_flag_is_refused(tmp_path: Path) -> None:
    # Without the flag the transform preserves nulls, and the dataset stage cannot
    # consume them under fail_closed. Publishing would create an artifact whose only
    # consumer must reject it.
    partition = _prepare(tmp_path, null_cell=True)
    decisions = _decision_document(tmp_path, "0" * 64)
    code = module.main(_argv(tmp_path, drop=False, decisions=decisions, partition=partition))
    assert code == 2
    assert not (tmp_path / "report.json").exists()


def test_a_missing_partition_is_a_configuration_failure(tmp_path: Path) -> None:
    _prepare(tmp_path)
    decisions = _decision_document(tmp_path, "0" * 64)
    code = module.main(
        _argv(tmp_path, drop=False, decisions=decisions, partition=date(2030, 1, 7))
    )
    assert code == 2


def test_requires_a_partition_selection(tmp_path: Path) -> None:
    _prepare(tmp_path)
    decisions = _decision_document(tmp_path, "0" * 64)
    argv = _argv(tmp_path, drop=False, decisions=decisions, partition=DATES[0].date())
    index = argv.index("--partition-date")
    del argv[index:index + 2]
    assert module.main(argv) == 2


def test_refuses_a_decisions_document_without_the_family(tmp_path: Path) -> None:
    partition = _prepare(tmp_path)
    path = tmp_path / "empty.json"
    path.write_text(json.dumps({"quality_decisions": {}}))
    code = module.main(_argv(tmp_path, drop=False, decisions=path, partition=partition))
    assert code == 2


def test_the_published_partition_path_is_the_stores_own_layout(tmp_path: Path) -> None:
    # The script must name a partition through the store's public path API rather
    # than rebuilding the layout from the four coordinates: the layout is a contract
    # of `FactorStore`, and a second copy of it drifts.
    from uq.contracts.factor_governance import FactorRegistry
    from uq.factors.store import FactorStore

    store = FactorStore(tmp_path, FactorRegistry(_ROOT))
    coordinates = dict(
        input_dataset="bars_daily", input_schema_version="v2",
        factor_set="basic", factor_version="2.0.0",
        partition_date=DATES[0].date(),
    )
    assert store.partition_path(**coordinates) == (
        tmp_path / "factors" / "dataset=bars_daily/schema_version=v2"
        / "factor_set=basic/factor_version=2.0.0"
        / f"date={DATES[0].date().isoformat()}"
    )
    # the private accessor delegates, so the two cannot fork
    assert store._partition(**coordinates) == store.partition_path(**coordinates)
