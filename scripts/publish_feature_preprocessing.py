#!/usr/bin/env python3
"""Publish a reviewed cross-sectional preprocessing artifact over a factor window.

`FeaturePreprocessorBuilder` computes the transform and `FeaturePreprocessingStore`
writes it, but nothing joined the two against governed inputs, so a v5 execute had
no way to produce the `feature_preprocessing_binding` it declares. This is that
entry point.

What it deliberately does NOT do: sign the quality review. A publication is only
meaningful if an independent reviewer attested it, so this script reads an
externally produced decision document and refuses to proceed without one. The
repository test key exists for tests; in `UQ_RUNTIME_MODE=production` the bind step
already refuses it (`src/uq/runtime.py:34`).

Ordering is the part that matters. Under `drop_incomplete_rows`, rows whose ordered
features contain a null are removed **before** the transform, so the cross-sectional
statistics come from exactly the rows that will train. This is the same order
Qlib's default learning pipeline uses (`DropnaLabel` then `CSZScoreNorm` in
`learn_processors`). The artifact then pins the *post-drop* frame in
`input_frame_sha256`, which is what the research stage re-checks at execute time.

Label-null filtering does not belong here. Pass the reviewed
`sample_construction` artifact with `--sample-construction-root` and
`--sample-construction-generation`; its selected frame is the transform input.

Usage:
  scripts/publish_feature_preprocessing.py \
      --factor-root data/factors-a500-store \
      --feature-schema-root data/research-root/governed \
      --preprocessing-root data/research-root/governed \
      --factor-set basic --factor-version 2.0.0 \
      --preprocess-name basic-standardized-v1 --semantic-version 1.0.0 \
      --transform standardize_cross_section \
      --drop-incomplete-rows \
      --quality-decisions-json evidence/.../quality-decisions.json \
      --out evidence/.../feature-preprocessing-publication.json

For unsigned review material, use `--candidate-frame-out` in place of
`--quality-decisions-json`. Candidate mode writes a Parquet frame and a report;
it does not publish feature schemas or a preprocessing artifact.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.parquet as parquet

from uq.contracts.factor_governance import FactorRegistry
from uq.contracts.model_layer import ModelContractLoader, model_manifest_identities
from uq.errors import ContractError
from uq.factors.store import FactorStore
from uq.models.feature_preprocessing import FeaturePreprocessorBuilder, complete_rows
from uq.models.factor_neutralization import FactorNeutralizationPreprocessorBuilder
from uq.models.factor_exposures import align_exposure_panel
from uq.models.features import FeatureSchemaBuilder
from uq.research_chain.owning_contracts import (
    FeaturePreprocessingStore,
    FactorExposureStore,
    FeatureSchemaStore,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _refuse(message: str) -> int:
    print(json.dumps({"status": "configuration_failure", "error": message}, ensure_ascii=False))
    return 2


def _read_partition_set(path: Path) -> list[str]:
    """Factor partition dates from a `factor_partition_set` binding or a bare list."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"unreadable factor partition set {path}: {exc}") from exc
    raw = document.get("partitions") if isinstance(document, dict) else document
    if not isinstance(raw, list) or not raw:
        raise SystemExit("factor partition set must be a non-empty list or an object with 'partitions'")
    dates: list[str] = []
    for item in raw:
        value = item.get("partition_date") if isinstance(item, dict) else item
        if not isinstance(value, str):
            raise SystemExit(f"factor partition entry has no date: {item!r}")
        dates.append(value)
    return sorted(set(dates))


def _load_decision(path: Path, family: str, subject_generation_id: str) -> dict[str, Any]:
    """Read an externally signed decision for `family` from a decisions document.

    Accepts either the wrapped `{"quality_decisions": {...}}` form the research CLI
    consumes, or a bare decision object.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractError(f"unreadable quality decisions {path}: {exc}") from exc
    if isinstance(document, dict) and "provider_command" in document:
        command = document["provider_command"]
        if not isinstance(command, list) or not command or not all(
            isinstance(item, str) and item for item in command
        ):
            raise ContractError("provider_command must be a non-empty list of strings")
        if document.get("provider_id") != "external-model-quality-reviewer-v1":
            raise ContractError("unsupported decision provider identity")
        from uq.research_chain.cli import _CommandDecisionProvider, _decision_provider_for_family

        provider = _CommandDecisionProvider(
            command=command,
            provider_config_ref=document.get(
                "provider_config_ref", "feature-preprocessing-publisher"
            ),
        )
        return dict(
            _decision_provider_for_family(provider, family)(
                subject_generation_id, subject_generation_id
            )
        )
    if isinstance(document, dict) and "quality_decisions" in document:
        decisions = document["quality_decisions"]
        if not isinstance(decisions, dict):
            raise ContractError("quality_decisions must be an object")
        decision = decisions.get(family)
        if decision is None:
            raise ContractError(f"quality decisions document has no entry for {family}")
        return decision
    if isinstance(document, dict) and document.get("binding_type"):
        return document
    raise ContractError(
        f"quality decisions {path} is neither a wrapped document nor a decision object"
    )


def _output_feature_schema(
    frame: pd.DataFrame, *, source_factor_set: str, source_factor_version: str,
    expected_status: str, contract_version: int = 1,
) -> dict[str, Any]:
    schema = FeatureSchemaBuilder(contract_version=contract_version).build(
        frame, source_factor_set=source_factor_set, source_factor_version=source_factor_version
    )
    for column in schema["columns"]:
        # The builder defaults every column to `identity`; a preprocessed schema has
        # to declare what actually happened to it, or the dataset writer refuses it.
        column["transform_status"] = expected_status
        column["source_factor"] = column["name"]
    schema["generation_id"], schema["manifest_digest_sha256"] = model_manifest_identities(
        schema, schema_name="feature_schema_v2" if contract_version == 2 else "feature_schema"
    )
    return schema


def _publish_schema(store: FeatureSchemaStore, schema: dict[str, Any]) -> dict[str, Any]:
    """Publish or reuse an immutable feature schema."""
    try:
        return store.publish(schema)
    except ContractError as exc:
        if "already published" not in str(exc):
            raise
        return store.read_schema(schema["generation_id"])


def _write_review_candidate(
    *, report_path: Path, frame_path: Path, manifest: dict[str, Any],
    output_frame: pd.DataFrame, input_schema: dict[str, Any],
    output_schema: dict[str, Any], exposure_coverage: dict[str, Any] | None,
) -> dict[str, Any]:
    """Persist review material without issuing a quality decision or publishing."""
    if frame_path.exists() or frame_path.is_symlink():
        raise ContractError(f"preprocessing candidate frame already exists: {frame_path}")
    if report_path.exists() or report_path.is_symlink():
        raise ContractError(f"preprocessing candidate report already exists: {report_path}")
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    output_frame.to_parquet(frame_path, index=False)
    with frame_path.open("rb") as candidate_file:
        checksum = hashlib.file_digest(candidate_file, "sha256").hexdigest()
    metadata = parquet.read_metadata(frame_path)
    if (
        metadata.schema.names != list(output_frame.columns)
        or metadata.num_rows != len(output_frame)
    ):
        frame_path.unlink(missing_ok=True)
        raise ContractError("preprocessing candidate readback mismatch")
    report = {
        "record_version": 1,
        "kind": "feature_preprocessing_review_candidate",
        "review_status": "pending_external_quality_decision",
        "required_decision": {
            "binding_type": "feature_preprocessing_v2"
            if manifest["contract_version"] == 2 else "feature_preprocessing_v1",
            "subject_generation_id": manifest["generation_id"],
            "subject_content_sha256": manifest["generation_id"],
            "status": "passed",
        },
        "preprocessing_manifest": manifest,
        "input_feature_schema": input_schema,
        "output_feature_schema": output_schema,
        "exposure_coverage": exposure_coverage,
        "frame_artifact": {
            "path": str(frame_path.relative_to(report_path.parent))
            if frame_path.is_relative_to(report_path.parent) else str(frame_path),
            "sha256": checksum,
            "row_count": metadata.num_rows,
            "columns": metadata.schema.names,
            "output_frame_sha256": manifest["output_frame_sha256"],
        },
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--factor-root", type=Path, required=True)
    parser.add_argument("--feature-schema-root", type=Path, required=True,
                        help="store root holding feature_schemas/ (usually <data-root>/governed)")
    parser.add_argument("--preprocessing-root", type=Path, required=True,
                        help="store root holding feature_preprocessing/ (usually <data-root>/governed)")
    parser.add_argument("--factor-set", required=True)
    parser.add_argument("--factor-version", required=True)
    parser.add_argument("--preprocess-name", required=True)
    parser.add_argument("--semantic-version", required=True)
    parser.add_argument("--transform", required=True,
                        choices=("standardize_cross_section", "rank_cross_section", "neutralize_factor_panel"))
    parser.add_argument("--min-group-observations", type=int, default=2)
    parser.add_argument("--factor-exposure-root", type=Path, default=None)
    parser.add_argument("--factor-exposure-generation", default=None)
    parser.add_argument("--neutralization-control", action="append", default=None,
                        choices=("industry", "market_cap", "liquidity"))
    parser.add_argument(
        "--drop-missing-exposure-rows",
        action="store_true",
        help="drop factor rows whose exact instrument/session has no reviewed exposure",
    )
    parser.add_argument(
        "--partition-set",
        type=Path,
        default=None,
        help="factor_partition_set binding JSON (or bare date list) naming the window's partitions",
    )
    parser.add_argument(
        "--partition-date",
        action="append",
        default=None,
        help="factor partition date; repeatable. Alternative to --partition-set.",
    )
    parser.add_argument(
        "--drop-incomplete-rows",
        action="store_true",
        help=(
            "drop rows with a null ordered feature BEFORE the transform. This is what "
            "`missing_policy: drop_incomplete_rows` expects at execute time: the "
            "artifact must attest the post-drop frame, or the stage's fingerprint check fails."
        ),
    )
    parser.add_argument(
        "--sample-construction-root",
        type=Path,
        default=None,
        help=(
            "governed store holding sample_construction/. When provided, the transform "
            "input is exactly that artifact's selected frame; label-null filtering has "
            "already happened there."
        ),
    )
    parser.add_argument(
        "--sample-construction-generation",
        default=None,
        help="generation id of the sample_construction artifact to transform",
    )
    parser.add_argument("--quality-decisions-json", type=Path,
                        help="externally signed decisions; the script never signs its own review")
    parser.add_argument("--candidate-frame-out", type=Path,
                        help="write a read-back review candidate without publishing or signing")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    if (args.candidate_frame_out is None) == (args.quality_decisions_json is None):
        return _refuse("provide exactly one of --candidate-frame-out or --quality-decisions-json")

    neutralization_controls = args.neutralization_control or []
    if args.transform == "neutralize_factor_panel":
        if args.factor_exposure_root is None or args.factor_exposure_generation is None:
            return _refuse(
                "neutralize_factor_panel requires --factor-exposure-root and --factor-exposure-generation"
            )
        canonical = [name for name in ("industry", "market_cap", "liquidity") if name in neutralization_controls]
        if not canonical or canonical != neutralization_controls:
            return _refuse("neutralization controls must be unique and use canonical order")
    elif args.factor_exposure_root is not None or args.factor_exposure_generation is not None or neutralization_controls:
        return _refuse("factor exposure options are only valid for neutralize_factor_panel")
    elif args.min_group_observations != 2:
        return _refuse("--min-group-observations is only valid for standardize/rank transforms")
    if args.transform != "neutralize_factor_panel" and args.drop_missing_exposure_rows:
        return _refuse("--drop-missing-exposure-rows is only valid for neutralize_factor_panel")

    if (args.sample_construction_root is None) != (args.sample_construction_generation is None):
        return _refuse(
            "--sample-construction-root and --sample-construction-generation must be provided together"
        )
    if args.sample_construction_root is None:
        if args.partition_set is None and not args.partition_date:
            return _refuse("provide --partition-set or at least one --partition-date")
        if args.partition_set is not None and args.partition_date:
            return _refuse("--partition-set and --partition-date are mutually exclusive")
    elif args.partition_set is not None or args.partition_date:
        return _refuse(
            "sample-construction input and factor partition selection are mutually exclusive"
        )
    dates = (
        _read_partition_set(args.partition_set)
        if args.partition_set is not None
        else sorted(set(args.partition_date))
    ) if args.sample_construction_root is None else []

    registry = FactorRegistry(PROJECT_ROOT)
    store = FactorStore(args.factor_root, registry)

    frames: list[pd.DataFrame] = []
    partition_ids: list[str] = []
    manifests: list[dict[str, Any]] = []
    sample_manifest: dict[str, Any] | None = None
    if args.sample_construction_root is not None:
        from uq.research_chain.owning_contracts import SampleConstructionStore

        sample_manifest, sample_frame = SampleConstructionStore(
            args.sample_construction_root
        ).read_frame(args.sample_construction_generation)
        ordered_features = list(sample_manifest["ordered_features"])
        factor_frame = sample_frame[
            ["instrument", "datetime", *ordered_features]
        ].copy(deep=False)
        partition_ids = list(sample_manifest["source_factor_generation_ids"])
        verified_manifests = store.read_manifests(partition_ids)
        manifests.extend(verified_manifests[generation_id] for generation_id in partition_ids)
        if sample_manifest["source_factor_set"] != args.factor_set:
            return _refuse(
                "sample construction factor set does not match --factor-set"
            )
        if sample_manifest["source_factor_version"] != args.factor_version:
            return _refuse(
                "sample construction factor version does not match --factor-version"
            )
    for value in dates:
        partition = store.partition_path(
            input_dataset="bars_daily",
            input_schema_version="v2",
            factor_set=args.factor_set,
            factor_version=args.factor_version,
            partition_date=pd.Timestamp(value).date(),
        )
        manifest_path = partition / "manifest.json"
        if not manifest_path.is_file():
            return _refuse(f"no factor partition for {value} under {partition}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        _manifest, frame = store.read_partition(manifest["generation_id"])
        frames.append(frame)
        manifests.append(manifest)
        partition_ids.append(manifest["generation_id"])

    if args.sample_construction_root is None:
        factor_frame = pd.concat(frames, ignore_index=True).sort_values(
            ["instrument", "datetime"], kind="mergesort"
        ).reset_index(drop=True)
    ordered_features = (
        list(sample_manifest["ordered_features"])
        if sample_manifest is not None
        else [c for c in factor_frame.columns if c not in ("instrument", "datetime")]
    )
    if not ordered_features:
        return _refuse("factor frame has no feature columns")

    dropped: dict[str, Any] = {}
    if sample_manifest is not None and args.drop_incomplete_rows:
        return _refuse(
            "--drop-incomplete-rows is invalid with a sample-construction input; "
            "row selection already happened there"
        )
    if sample_manifest is not None and factor_frame[ordered_features].isna().any().any():
        return _refuse(
            "sample construction contains null features; the selection policy should "
            "have removed them"
        )
    if args.drop_incomplete_rows:
        incomplete = factor_frame[ordered_features].isna().any(axis=1)
        if incomplete.any():
            kept = complete_rows(factor_frame, ordered_features)
            dropped = {
                "rows": int(len(factor_frame) - len(kept)),
                "instruments_fully_dropped": int(
                    len(set(factor_frame["instrument"]) - set(kept["instrument"]))
                ),
                "per_feature": {
                    name: int(count)
                    for name, count in factor_frame[ordered_features].isna().sum().items()
                    if count
                },
            }
            factor_frame = kept
    elif factor_frame[ordered_features].isna().any().any():
        # Without the flag the transform preserves nulls, which the dataset stage
        # cannot consume under fail_closed. Refuse rather than publish an artifact
        # whose only consumer will reject it.
        counts = {
            name: int(count)
            for name, count in factor_frame[ordered_features].isna().sum().items()
            if count
        }
        return _refuse(
            "factor frame contains null features; pass --drop-incomplete-rows or fix the input: "
            f"{counts}"
        )

    exposure_manifest: dict[str, Any] | None = None
    exposure_frame: pd.DataFrame | None = None
    exposure_coverage: dict[str, Any] | None = None
    try:
        if args.transform == "neutralize_factor_panel":
            exposure_manifest, exposure_panel = FactorExposureStore(
                args.factor_exposure_root
            ).read_frame(args.factor_exposure_generation)
            if exposure_manifest["controls"] != neutralization_controls:
                return _refuse("neutralization controls do not match the published exposure panel")
            source_rows = int(len(factor_frame))
            source_instruments = int(factor_frame["instrument"].nunique())
            exposure_keys = set(zip(
                exposure_panel["instrument"].astype(str),
                exposure_panel["datetime"].astype(str),
            ))
            factor_dates = pd.to_datetime(factor_frame["datetime"]).dt.strftime("%Y-%m-%d")
            covered = pd.Series([
                (str(instrument), day) in exposure_keys
                for instrument, day in zip(factor_frame["instrument"], factor_dates)
            ], index=factor_frame.index)
            missing = ~covered
            dropped_missing_rows = int(missing.sum())
            missing_instruments = set(factor_frame.loc[missing, "instrument"].astype(str))
            matched_instruments = set(factor_frame.loc[covered, "instrument"].astype(str))
            exposure_coverage = {
                "policy": (
                    "drop_missing_exposure_rows"
                    if args.drop_missing_exposure_rows
                    else "refuse_on_missing_exposure"
                ),
                "factor_rows_before_exposure_alignment": source_rows,
                "factor_instruments_before_exposure_alignment": source_instruments,
                "matched_rows": int(covered.sum()),
                "matched_instruments": len(matched_instruments),
                "dropped_missing_exposure_rows": dropped_missing_rows,
                "dropped_missing_exposure_instruments": len(missing_instruments),
                "fully_dropped_missing_exposure_instruments": len(
                    missing_instruments - matched_instruments
                ),
                "source_coverage_complete": dropped_missing_rows == 0,
            }
            if args.drop_missing_exposure_rows and dropped_missing_rows:
                factor_frame = factor_frame.loc[covered].reset_index(drop=True)
                if factor_frame.empty:
                    return _refuse("all factor rows lack a reviewed exposure")
            exposure_frame = align_exposure_panel(
                factor_frame, exposure_panel, neutralization_controls
            )
            builder = FactorNeutralizationPreprocessorBuilder(
                preprocess_name=args.preprocess_name,
                semantic_version=args.semantic_version,
                controls=neutralization_controls,
            )
            transformed = builder.transform(factor_frame, exposure_frame)
        else:
            builder = FeaturePreprocessorBuilder(
                preprocess_name=args.preprocess_name,
                semantic_version=args.semantic_version,
                transform=args.transform,
                min_group_observations=args.min_group_observations,
            )
            transformed = builder.transform(factor_frame, ordered_features)
    except ContractError as exc:
        return _refuse(f"preprocessing transform refused: {exc}")

    source_factor_set = manifests[0]["factor_set"]
    source_factor_version = manifests[0]["factor_version"]
    input_schema = FeatureSchemaBuilder().build(
        factor_frame, source_factor_set=source_factor_set,
        source_factor_version=source_factor_version,
    )
    output_schema = _output_feature_schema(
        transformed, source_factor_set=source_factor_set,
        source_factor_version=source_factor_version,
        expected_status=(
            "neutralized" if args.transform == "neutralize_factor_panel"
            else "standardized" if args.transform == "standardize_cross_section" else "ranked"
        ),
        contract_version=2 if args.transform == "neutralize_factor_panel" else 1,
    )
    if args.candidate_frame_out is None:
        schema_store = FeatureSchemaStore(args.feature_schema_root)
        input_schema = _publish_schema(schema_store, input_schema)
        output_schema = _publish_schema(schema_store, output_schema)

    try:
        build_arguments = {
            "input_factor_set": source_factor_set,
            "input_factor_version": source_factor_version,
            "input_factor_generation_ids": partition_ids,
            "ordered_features": ordered_features,
            "input_feature_schema": input_schema,
            "output_feature_schema": output_schema,
        }
        if exposure_manifest is not None and exposure_frame is not None:
            manifest = builder.build(
                factor_frame, transformed, **build_arguments,
                exposure_manifest=exposure_manifest, exposure_frame=exposure_frame,
            )
        else:
            manifest = builder.build(factor_frame, transformed, **build_arguments)
    except ContractError as exc:
        return _refuse(f"preprocessing build refused: {exc}")

    if args.candidate_frame_out is not None:
        try:
            report = _write_review_candidate(
                report_path=args.out, frame_path=args.candidate_frame_out,
                manifest=manifest, output_frame=transformed,
                input_schema=input_schema, output_schema=output_schema,
                exposure_coverage=exposure_coverage,
            )
        except (ContractError, OSError, ValueError) as exc:
            return _refuse(f"preprocessing review candidate failed: {exc}")
        print(json.dumps({
            "status": report["review_status"],
            "generation_id": manifest["generation_id"],
            "rows": len(transformed),
            "out": str(args.out),
        }, ensure_ascii=False))
        return 0

    try:
        decision = _load_decision(
            args.quality_decisions_json,
            "feature_preprocessing_v2"
            if args.transform == "neutralize_factor_panel"
            else "feature_preprocessing",
            manifest["generation_id"],
        )
    except ContractError as exc:
        return _refuse(str(exc))
    try:
        published = FeaturePreprocessingStore(args.preprocessing_root).publish(
            manifest, quality_decision=decision
        )
    except ContractError as exc:
        if "already published" in str(exc):
            published = FeaturePreprocessingStore(args.preprocessing_root).read_manifest(
                manifest["generation_id"]
            )
        else:
            return _refuse(f"preprocessing publication refused: {exc}")

    report = {
        "record_version": 1,
        "kind": "feature_preprocessing_publication",
        "window": {
            "partitions": dates,
            "sessions": len(dates) if dates else None,
            "sample_construction": (
                None if sample_manifest is None
                else {
                    "window_start": sample_manifest["window_start"],
                    "window_end": sample_manifest["window_end"],
                }
            ),
        },
        "factor": {"set": source_factor_set, "version": source_factor_version,
                   "generation_ids": partition_ids},
        "transform": args.transform,
        "factor_exposure": None if exposure_manifest is None else {
            "generation_id": exposure_manifest["generation_id"],
            "manifest_digest_sha256": exposure_manifest["manifest_digest_sha256"],
            "data_checksum_sha256": exposure_manifest["data_checksum_sha256"],
            "source_id": exposure_manifest["source_id"],
            "source_approval_ref": exposure_manifest["source_approval_ref"],
        },
        "preprocess_name": args.preprocess_name,
        "semantic_version": args.semantic_version,
        "ordered_features": ordered_features,
        "rows": int(len(factor_frame)),
        "instruments": int(factor_frame["instrument"].nunique()),
        "sample_construction_generation_id": (
            None if sample_manifest is None else sample_manifest["generation_id"]
        ),
        "dropped_incomplete_rows": dropped,
        "drop_incomplete_rows_enabled": bool(args.drop_incomplete_rows),
        "exposure_coverage": exposure_coverage,
        "input_frame_sha256": manifest["input_frame_sha256"],
        "output_frame_sha256": manifest["output_frame_sha256"],
        "generation_id": published["generation_id"],
        "manifest_digest_sha256": published["manifest_digest_sha256"],
        "binding": {
            "family": "feature_preprocessing",
            "generation_id": published["generation_id"],
            "manifest_digest_sha256": published["manifest_digest_sha256"],
        },
        "review": {
            "source": str(args.quality_decisions_json),
            "status": decision.get("status"),
            "signed_by_script": False,
            "note": (
                "the decision is read from an external document; this entry point never "
                "signs a review of its own output"
            ),
        },
        "stores": {
            "factor_root": str(args.factor_root),
            "feature_schema_root": str(args.feature_schema_root),
            "preprocessing_root": str(args.preprocessing_root),
            "tracked": False,
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "generation_id": published["generation_id"],
        "rows": len(factor_frame),
        "instruments": int(factor_frame["instrument"].nunique()),
        "dropped": dropped.get("rows", 0),
        "dropped_missing_exposure_rows": (
            0 if exposure_coverage is None
            else exposure_coverage["dropped_missing_exposure_rows"]
        ),
        "out": str(args.out),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
